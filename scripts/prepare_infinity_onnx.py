from __future__ import annotations

import argparse
import gc
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

TaskType = Literal["embedding", "reranker"]
QuantArch = Literal["arm64", "avx2"]

QUANTIZED_CACHE_SCHEMA_VERSION = 3
ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = ROOT_DIR / ".cache" / "infinity_onnx"
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"
DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-v2-m3"


def _default_omp_threads() -> int:
    raw = os.environ.get("OMP_NUM_THREADS", "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    return 4


@dataclass(frozen=True)
class ModelSpec:
    model_name: str
    task: TaskType
    subdir: str


def _configure_cpu_threads(omp_num_threads: int) -> None:
    threads = str(max(1, omp_num_threads))
    os.environ.setdefault("OMP_NUM_THREADS", threads)
    os.environ.setdefault("OPENBLAS_NUM_THREADS", threads)
    os.environ.setdefault("MKL_NUM_THREADS", threads)
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


def _detect_quantization_arch() -> QuantArch:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return "avx2"


def _needs_trust_remote_code(model_name: str) -> bool:
    return model_name.startswith("jinaai/")


def _list_repo_files_safe(model_name: str) -> set[str]:
    local_path = Path(model_name)
    if local_path.exists():
        return {p.relative_to(local_path).as_posix() for p in local_path.rglob("*") if p.is_file()}
    try:
        from huggingface_hub import list_repo_files
        from huggingface_hub.errors import HfHubHTTPError
    except ImportError:
        return set()
    try:
        return set(list_repo_files(model_name))
    except (OSError, ValueError, RuntimeError, HfHubHTTPError) as exc:
        logger.debug("HF 저장소 파일 목록 조회 생략 (%s): %s", model_name, exc)
        return set()


def _copy_dereferenced_tree(
    src_dir: Path,
    dst_dir: Path,
    *,
    skip_suffixes: tuple[str, ...] = (),
) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for entry in src_dir.iterdir():
        if entry.name.startswith("."):
            continue
        target = dst_dir / entry.name
        if entry.is_dir() and not entry.is_symlink():
            _copy_dereferenced_tree(entry, target, skip_suffixes=skip_suffixes)
            continue
        resolved = entry.resolve()
        if resolved.is_dir():
            _copy_dereferenced_tree(resolved, target, skip_suffixes=skip_suffixes)
        elif resolved.is_file():
            if skip_suffixes and entry.suffix in skip_suffixes:
                continue
            shutil.copyfile(resolved, target)


def _export_fp32_onnx_to_staging(
    *,
    model_name: str,
    task: TaskType,
    staging_dir: Path,
    omp_num_threads: int = 4,
) -> Path:
    """PyTorch HF 모델을 `staging_dir`에 FP32 ONNX와 메타데이터로 내보낸다.

    Gemm 정규화와 INT8 양자화 전에 OS가 PyTorch·변환 버퍼 메모리를 완전히 회수할 수 있게
    단명 서브프로세스에서 실행한다.
    """
    _configure_cpu_threads(omp_num_threads)
    from optimum.exporters.onnx import main_export
    from transformers import AutoConfig, AutoTokenizer

    staging_dir.mkdir(parents=True, exist_ok=True)
    fp32_dir = staging_dir / "_fp32_src"
    fp32_dir.mkdir(parents=True, exist_ok=True)

    trust_remote_code = _needs_trust_remote_code(model_name)
    optimum_task = "feature-extraction" if task == "embedding" else "text-classification"

    logger.info("FP32 ONNX 내보내기 시작 (%s, optimum task=%s)...", model_name, optimum_task)
    main_export(
        model_name_or_path=model_name,
        output=fp32_dir,
        task=optimum_task,
        device="cpu",
        trust_remote_code=trust_remote_code,
    )

    config = AutoConfig.from_pretrained(model_name, trust_remote_code=trust_remote_code)
    config.save_pretrained(str(staging_dir))
    tokenizer = AutoTokenizer.from_pretrained(model_name, trust_remote_code=trust_remote_code)
    tokenizer.save_pretrained(str(staging_dir))

    # 임베딩 모델은 SentenceTransformer 모듈 설정(modules.json, 1_Pooling/*, 2_Normalize/*)을 함께 보존한다.
    if task == "embedding":
        local_model_dir = Path(model_name)
        if local_model_dir.is_dir():
            for rel_name in ("modules.json", "config_sentence_transformers.json", "sentence_bert_config.json"):
                src_file = local_model_dir / rel_name
                if src_file.is_file():
                    shutil.copyfile(src_file.resolve(), staging_dir / rel_name)
            for subdir_name in ("1_Pooling", "2_Normalize"):
                src_subdir = local_model_dir / subdir_name
                if src_subdir.is_dir():
                    _copy_dereferenced_tree(src_subdir, staging_dir / subdir_name)
        else:
            from huggingface_hub import snapshot_download

            meta_snap = Path(
                snapshot_download(
                    repo_id=model_name,
                    allow_patterns=[
                        "modules.json",
                        "config_sentence_transformers.json",
                        "sentence_bert_config.json",
                        "1_Pooling/*",
                        "2_Normalize/*",
                    ],
                )
            )
            _copy_dereferenced_tree(meta_snap, staging_dir)

    onnx_candidates = list(fp32_dir.glob("*.onnx"))
    if not onnx_candidates:
        raise RuntimeError(f"ONNX export for '{model_name}' produced no .onnx files in {fp32_dir}.")
    return onnx_candidates[0]


def _stage_prebuilt_fp32_onnx(
    *,
    model_name: str,
    staging_dir: Path,
) -> Path:
    """PyTorch나 ORT를 로드하지 않고 HF 저장소의 메타데이터와 사전 변환된 FP32 `onnx/`만 내려받는다."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    fp32_dir = staging_dir / "_fp32_src"
    fp32_dir.mkdir(parents=True, exist_ok=True)

    weight_suffixes = (".bin", ".safetensors", ".pt", ".msgpack", ".h5", ".jpg", ".png")
    local_model_dir = Path(model_name)
    if local_model_dir.is_dir():
        snap_dir = local_model_dir
    else:
        from huggingface_hub import snapshot_download

        logger.info("사전 변환된 FP32 ONNX와 메타데이터 다운로드 중 (%s, PyTorch 가중치 제외)...", model_name)
        snap_dir = Path(
            snapshot_download(
                repo_id=model_name,
                ignore_patterns=[
                    "*.bin",
                    "*.safetensors",
                    "*.pt",
                    "*.msgpack",
                    "*.h5",
                    "imgs/*",
                    "assets/*",
                    "*.jpg",
                    "*.png",
                ],
            )
        )

    for entry in snap_dir.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.name == "onnx":
            # ONNX 외부 데이터 검증기가 model.onnx_data를 인식하도록 심볼릭 링크를 실제 파일로 복사한다.
            _copy_dereferenced_tree(entry, fp32_dir)
        else:
            target = staging_dir / entry.name
            if entry.is_dir() and not entry.is_symlink():
                _copy_dereferenced_tree(entry, target, skip_suffixes=weight_suffixes)
            else:
                resolved = entry.resolve()
                if resolved.is_file() and entry.suffix not in weight_suffixes:
                    shutil.copyfile(resolved, target)

    onnx_path = fp32_dir / "model.onnx"
    if not onnx_path.exists():
        candidates = list(fp32_dir.glob("*.onnx"))
        if not candidates:
            raise RuntimeError(f"Pre-exported ONNX not found in {fp32_dir}")
        onnx_path = candidates[0]
    return onnx_path


def _normalize_embedding_onnx_output_names(onnx_path: Path) -> None:
    """optimum `ORTModelForFeatureExtraction` 호환을 위해 출력명 `token_embeddings`를 `last_hidden_state`로 변경한다.

    BAAI/bge-m3 공식 사전 변환 ONNX는 CLS 풀링 대상 텐서 이름이 `token_embeddings`로 되어 있다.
    외부 텐서를 로드하지 않고 그래프 메타데이터만 수정하므로 50ms 이내에 끝나며 외부 텐서 참조도 유지된다.
    """
    import onnx

    proto = onnx.load(onnx_path.as_posix(), load_external_data=False)
    output_names = {out.name for out in proto.graph.output}
    if "last_hidden_state" in output_names or "token_embeddings" not in output_names:
        return

    for out in proto.graph.output:
        if out.name == "token_embeddings":
            out.name = "last_hidden_state"
    for vi in proto.graph.value_info:
        if vi.name == "token_embeddings":
            vi.name = "last_hidden_state"
    for node in proto.graph.node:
        for i, name in enumerate(node.output):
            if name == "token_embeddings":
                node.output[i] = "last_hidden_state"
        for i, name in enumerate(node.input):
            if name == "token_embeddings":
                node.input[i] = "last_hidden_state"

    onnx.save_model(proto, onnx_path.as_posix(), save_as_external_data=False)
    logger.info("ONNX 그래프 출력명 변경 완료 ('token_embeddings' -> 'last_hidden_state', %s)", onnx_path)


def _trim_glibc_heap() -> None:
    with suppress(OSError, AttributeError):
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)


def _normalize_gemm_in_staging(staging_dir: Path) -> None:
    """양자화 단계의 재로딩을 피하기 위해 격리 서브프로세스에서 Gemm 노드를 MatMul+Add로 분해한다."""
    import onnx
    from onnxruntime.quantization.onnx_model import ONNXModel

    fp32_dir = staging_dir / "_fp32_src"
    onnx_candidates = [fp32_dir / "model.onnx"] if (fp32_dir / "model.onnx").exists() else list(fp32_dir.glob("*.onnx"))
    if not onnx_candidates:
        return
    fp32_onnx = onnx_candidates[0]

    graph_only = onnx.load(fp32_onnx.as_posix(), load_external_data=False)
    has_gemm = any(node.op_type == "Gemm" for node in graph_only.graph.node)
    del graph_only
    if not has_gemm:
        return

    logger.info("양자화 전 Gemm 노드 분해 중 (%s)...", fp32_onnx)
    model_proto = onnx.load(fp32_onnx.as_posix())
    onnx_model = ONNXModel(model_proto)
    onnx_model.replace_gemm_with_matmul()

    out_tmp = fp32_dir / "_rewritten"
    out_tmp.mkdir(parents=True, exist_ok=True)
    rewritten_onnx = out_tmp / fp32_onnx.name
    onnx.save_model(
        onnx_model.model,
        rewritten_onnx.as_posix(),
        save_as_external_data=True,
        all_tensors_to_one_file=True,
        location=fp32_onnx.name + ".data",
    )

    for entry in list(fp32_dir.iterdir()):
        if entry == out_tmp:
            continue
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        elif entry.suffix in (".onnx", ".onnx_data", ".data") or entry.name.startswith("Constant_"):
            entry.unlink(missing_ok=True)
    for entry in list(out_tmp.iterdir()):
        shutil.move(str(entry), str(fp32_dir / entry.name))
    shutil.rmtree(out_tmp, ignore_errors=True)


def _quantize_onnx_file_in_staging(
    *,
    model_name: str,
    task: TaskType,
    staging_dir: Path,
    output_dir: Path,
    arch: QuantArch,
    omp_num_threads: int = 4,
) -> Path:
    """`staging_dir/_fp32_src/*.onnx`를 동적 INT8 양자화해 `staging_dir/model.onnx`로 저장한다.

    `staging_dir`를 `output_dir`로 교체해도 외부 텐서 상대 경로가 깨지지 않도록
    `use_external_data_format=True`로 `staging_dir/model.onnx`에 직접 기록한다.
    """
    _configure_cpu_threads(omp_num_threads)
    import onnx
    from onnxruntime.quantization import (
        QuantType,
        onnx_quantizer,
        quant_utils,
        quantize_dynamic,
    )

    fp32_dir = staging_dir / "_fp32_src"
    onnx_candidates = [fp32_dir / "model.onnx"] if (fp32_dir / "model.onnx").exists() else list(fp32_dir.glob("*.onnx"))
    if not onnx_candidates:
        raise RuntimeError(f"No FP32 .onnx file found under {fp32_dir}")
    fp32_onnx = onnx_candidates[0]

    # Infinity `--engine optimum`이 바로 로드하고 protobuf 내부 외부 텐서 상대 경로도 유지되도록
    # 스테이징 루트에 `model.onnx`로 직접 출력한다.
    quantized_out = staging_dir / "model.onnx"

    graph_only = onnx.load(fp32_onnx.as_posix(), load_external_data=False)
    has_gemm = any(node.op_type == "Gemm" for node in graph_only.graph.node)
    del graph_only

    def _low_mem_save_and_reload(model_proto: onnx.ModelProto) -> onnx.ModelProto:
        if not has_gemm:
            return model_proto
        with tempfile.TemporaryDirectory(prefix="ort.quant.", dir=str(staging_dir)) as quant_tmp_dir:
            tmp_model_path = Path(quant_tmp_dir) / "model.onnx"
            onnx.save_model(model_proto, tmp_model_path.as_posix(), save_as_external_data=True)
            model_proto.Clear()
            gc.collect()
            _trim_glibc_heap()
            return quant_utils.load_model_with_shape_infer(tmp_model_path)

    orig_save_and_reload = getattr(onnx_quantizer, "save_and_reload_model_with_shape_infer", None)
    if orig_save_and_reload is not None:
        onnx_quantizer.save_and_reload_model_with_shape_infer = _low_mem_save_and_reload
    try:
        logger.info("동적 INT8 양자화 실행 중 (%s -> %s, arch=%s)...", fp32_onnx, quantized_out, arch)
        quantize_dynamic(
            model_input=fp32_onnx,
            model_output=quantized_out,
            op_types_to_quantize=["MatMul", "Attention", "LSTM", "Transpose", "EmbedLayerNormalization"],
            per_channel=True,
            reduce_range=(arch == "avx2"),
            weight_type=QuantType.QInt8,
            use_external_data_format=True,
            extra_options={
                "WeightSymmetric": True,
                "ActivationSymmetric": False,
                "MatMulConstBOnly": True,
            },
        )
    finally:
        if orig_save_and_reload is not None:
            onnx_quantizer.save_and_reload_model_with_shape_infer = orig_save_and_reload

    if task == "embedding":
        _normalize_embedding_onnx_output_names(quantized_out)

    shutil.rmtree(fp32_dir, ignore_errors=True)

    onnx_files = [
        p
        for p in staging_dir.iterdir()
        if p.is_file() and (p.name == "model.onnx" or p.name.startswith("model.onnx"))
    ]
    total_onnx_bytes = sum(p.stat().st_size for p in onnx_files)
    ready_payload = {
        "schema_version": QUANTIZED_CACHE_SCHEMA_VERSION,
        "model_name": model_name,
        "task": task,
        "arch": arch,
        "file_name": "model.onnx",
        "files": sorted(p.name for p in onnx_files),
        "size_mb": round(total_onnx_bytes / (1024 * 1024), 2),
        "created_at": time.time(),
    }
    (staging_dir / ".quantized_ready").write_text(
        json.dumps(ready_payload, indent=2),
        encoding="utf-8",
    )

    # 비루트 컨테이너 UID에서 `:ro` 바인드 마운트를 읽을 수 있도록 전역 읽기 권한을 부여한다.
    os.chmod(staging_dir, 0o755)
    for root_str, dirnames, filenames in os.walk(staging_dir):
        root_path = Path(root_str)
        for dirname in dirnames:
            os.chmod(root_path / dirname, 0o755)
        for filename in filenames:
            os.chmod(root_path / filename, 0o644)

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    backup_dir: Path | None = None
    if output_dir.exists():
        backup_dir = output_dir.parent / f".old_{output_dir.name}_{os.getpid()}_{int(time.time() * 1000)}"
        try:
            os.rename(output_dir, backup_dir)
        except OSError:
            shutil.rmtree(output_dir, ignore_errors=True)
            backup_dir = None
    try:
        os.rename(staging_dir, output_dir)
    except OSError:
        shutil.rmtree(output_dir, ignore_errors=True)
        shutil.move(str(staging_dir), str(output_dir))
    finally:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

    logger.info("Infinity ONNX INT8 캐시 준비 완료 (%s, %.1f MiB)", output_dir, ready_payload["size_mb"])
    return output_dir


def _run_helper_subprocess(args: list[str], *, omp_num_threads: int) -> None:
    cmd = [sys.executable, "-m", "scripts.prepare_infinity_onnx", *args]
    env = os.environ.copy()
    env.setdefault("OMP_NUM_THREADS", str(max(1, omp_num_threads)))
    env.setdefault("OPENBLAS_NUM_THREADS", str(max(1, omp_num_threads)))
    env.setdefault("MKL_NUM_THREADS", str(max(1, omp_num_threads)))
    env.setdefault("TOKENIZERS_PARALLELISM", "false")

    proc = subprocess.run(cmd, cwd=str(ROOT_DIR), env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Infinity ONNX prep subprocess failed (exit={proc.returncode}): {' '.join(args)}")


def _is_ready_cache(
    target_dir: Path,
    *,
    model_name: str,
    arch: QuantArch,
    task: TaskType | None = None,
) -> bool:
    ready_marker = target_dir / ".quantized_ready"
    model_onnx = target_dir / "model.onnx"
    config_json = target_dir / "config.json"
    if not (ready_marker.is_file() and model_onnx.is_file() and config_json.is_file()):
        return False
    try:
        meta = json.loads(ready_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(meta, dict):
        return False
    if (
        meta.get("schema_version") != QUANTIZED_CACHE_SCHEMA_VERSION
        or meta.get("model_name") != model_name
        or meta.get("arch") != arch
        or meta.get("file_name") != "model.onnx"
    ):
        return False
    if task is not None and meta.get("task") != task:
        return False
    files = meta.get("files")
    if not isinstance(files, list) or "model.onnx" not in files:
        return False
    for rel_name in files:
        if not isinstance(rel_name, str) or not rel_name or "/" in rel_name or "\\" in rel_name:
            return False
        candidate = target_dir / rel_name
        if not candidate.is_file() or candidate.stat().st_size <= 0:
            return False
    return config_json.stat().st_size > 0


def prepare_model(
    *,
    model_name: str,
    task: TaskType,
    target_dir: Path,
    arch: QuantArch,
    omp_num_threads: int = 4,
    force: bool = False,
) -> Path:
    """Infinity `--engine optimum`용 단일 INT8 ONNX 모델 디렉터리를 준비한다."""
    if not force and _is_ready_cache(target_dir, model_name=model_name, arch=arch, task=task):
        logger.info("기존 Infinity ONNX INT8 캐시 재사용 (%s)", target_dir)
        return target_dir

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix=f".staging_{target_dir.name}_", dir=str(target_dir.parent)))
    repo_files = _list_repo_files_safe(model_name)
    has_prebuilt_fp32_onnx = any(f.startswith("onnx/") and f.endswith(".onnx") for f in repo_files)

    try:
        if has_prebuilt_fp32_onnx:
            logger.info("사전 변환 FP32 ONNX 스테이징 중 (%s)...", model_name)
            _stage_prebuilt_fp32_onnx(model_name=model_name, staging_dir=staging_dir)
        else:
            logger.info("격리 FP32 ONNX 변환 서브프로세스 실행 (%s)...", model_name)
            _run_helper_subprocess(
                [
                    "--mode",
                    "export-fp32",
                    "--model",
                    model_name,
                    "--task",
                    task,
                    "--staging-dir",
                    str(staging_dir),
                    "--omp-threads",
                    str(omp_num_threads),
                ],
                omp_num_threads=omp_num_threads,
            )

        _run_helper_subprocess(
            [
                "--mode",
                "normalize-gemm",
                "--model",
                model_name,
                "--task",
                task,
                "--staging-dir",
                str(staging_dir),
                "--omp-threads",
                str(omp_num_threads),
            ],
            omp_num_threads=omp_num_threads,
        )

        logger.info("격리 INT8 양자화 서브프로세스 실행 (%s)...", model_name)
        _run_helper_subprocess(
            [
                "--mode",
                "quantize-onnx",
                "--model",
                model_name,
                "--task",
                task,
                "--staging-dir",
                str(staging_dir),
                "--output-dir",
                str(target_dir),
                "--arch",
                arch,
                "--omp-threads",
                str(omp_num_threads),
            ],
            omp_num_threads=omp_num_threads,
        )
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    if not _is_ready_cache(target_dir, model_name=model_name, arch=arch, task=task):
        raise RuntimeError(f"Infinity ONNX cache missing after preparation for '{model_name}' at {target_dir}.")
    return target_dir


def prepare_all_models(
    *,
    output_dir: Path,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    reranker_model: str = DEFAULT_RERANKER_MODEL,
    arch: QuantArch | None = None,
    omp_num_threads: int = 4,
    force: bool = False,
) -> dict[str, Path]:
    """임베딩(`bge-m3`)과 리랭커(`bge-reranker-v2-m3`) INT8 ONNX 캐시를 모두 준비한다."""
    resolved_arch = arch or _detect_quantization_arch()
    specs = (
        ModelSpec(model_name=embedding_model, task="embedding", subdir="bge-m3"),
        ModelSpec(model_name=reranker_model, task="reranker", subdir="bge-reranker-v2-m3"),
    )
    results: dict[str, Path] = {}
    for spec in specs:
        target = output_dir / spec.subdir
        results[spec.subdir] = prepare_model(
            model_name=spec.model_name,
            task=spec.task,
            target_dir=target,
            arch=resolved_arch,
            omp_num_threads=omp_num_threads,
            force=force,
        )
    return results


def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        description="Prepare pre-quantized INT8 ONNX model cache for self-hosted Infinity (--engine optimum)."
    )
    parser.add_argument(
        "--mode",
        choices=["prepare", "export-fp32", "normalize-gemm", "quantize-onnx"],
        default="prepare",
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--embedding-model", default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--reranker-model", default=DEFAULT_RERANKER_MODEL)
    parser.add_argument("--model", default="")
    parser.add_argument("--task", choices=["embedding", "reranker"], default="embedding")
    parser.add_argument("--staging-dir", type=Path, default=None)
    parser.add_argument("--arch", choices=["arm64", "avx2"], default=_detect_quantization_arch())
    parser.add_argument("--omp-threads", type=int, default=_default_omp_threads())
    parser.add_argument("--force", action="store_true", help="Rebuild even when ready marker exists.")
    args = parser.parse_args()

    if args.mode == "prepare":
        started = time.perf_counter()
        prepared = prepare_all_models(
            output_dir=args.output_dir,
            embedding_model=args.embedding_model,
            reranker_model=args.reranker_model,
            arch=args.arch,
            omp_num_threads=args.omp_threads,
            force=args.force,
        )
        elapsed = time.perf_counter() - started
        summary = {
            "status": "ready",
            "arch": args.arch,
            "elapsed_sec": round(elapsed, 2),
            "models": {k: str(v) for k, v in prepared.items()},
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    if args.staging_dir is None:
        raise ValueError(f"--staging-dir is required for --mode {args.mode}")

    if args.mode == "export-fp32":
        if not args.model:
            raise ValueError("--model is required for --mode export-fp32")
        _export_fp32_onnx_to_staging(
            model_name=args.model,
            task=args.task,
            staging_dir=args.staging_dir,
            omp_num_threads=args.omp_threads,
        )
    elif args.mode == "normalize-gemm":
        _normalize_gemm_in_staging(args.staging_dir)
    else:
        if not args.model:
            raise ValueError("--model is required for --mode quantize-onnx")
        _quantize_onnx_file_in_staging(
            model_name=args.model,
            task=args.task,
            staging_dir=args.staging_dir,
            output_dir=args.output_dir,
            arch=args.arch,
            omp_num_threads=args.omp_threads,
        )


if __name__ == "__main__":
    _main()
