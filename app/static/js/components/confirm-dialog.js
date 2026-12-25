const confirmDialog = document.getElementById("confirm-dialog");
const confirmDialogForm = document.getElementById("confirm-dialog-form");
const confirmDialogTitle = document.getElementById("confirm-dialog-title");
const confirmDialogMessage = document.getElementById("confirm-dialog-message");
const confirmDialogSub = document.getElementById("confirm-dialog-sub");
const confirmDialogError = document.getElementById("confirm-dialog-error");
const confirmDialogCancel = document.getElementById("confirm-dialog-cancel");
const confirmDialogOk = document.getElementById("confirm-dialog-ok");

let activeResolver = null;
let activeHandler = null;
let activeBusy = false;

function setDialogError(msg) {
  if (!msg) {
    confirmDialogError.textContent = "";
    confirmDialogError.hidden = true;
    return;
  }
  confirmDialogError.textContent = msg;
  confirmDialogError.hidden = false;
}

function setBusy(busy, label = "") {
  activeBusy = busy;
  confirmDialogOk.disabled = busy;
  confirmDialogCancel.disabled = busy;
  if (label) {
    confirmDialogOk.textContent = label;
  }
}

confirmDialogCancel.addEventListener("click", () => {
  if (activeBusy) {
    return;
  }
  confirmDialog.close("cancel");
});

confirmDialog.addEventListener("cancel", (event) => {
  if (activeBusy) {
    event.preventDefault();
  }
});

confirmDialog.addEventListener("close", () => {
  confirmDialog.returnValue = "";
  const resolver = activeResolver;
  activeResolver = null;
  activeHandler = null;
  activeBusy = false;
  confirmDialogOk.disabled = false;
  confirmDialogCancel.disabled = false;
  setDialogError("");
  if (resolver) {
    resolver({ confirmed: false, result: null });
  }
});

confirmDialogForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (activeBusy) {
    return;
  }
  setDialogError("");

  if (typeof activeHandler === "function") {
    const prevLabel = confirmDialogOk.textContent;
    setBusy(true, "처리 중…");
    try {
      const outcome = await activeHandler();
      const resolver = activeResolver;
      activeResolver = null;
      activeHandler = null;
      setBusy(false, prevLabel);
      confirmDialog.close("confirmed");
      if (resolver) {
        resolver({ confirmed: true, result: outcome });
      }
    } catch (err) {
      setBusy(false, prevLabel);
      setDialogError(err instanceof Error ? err.message : String(err));
    }
    return;
  }

  const resolver = activeResolver;
  activeResolver = null;
  confirmDialog.close("confirmed");
  if (resolver) {
    resolver({ confirmed: true, result: null });
  }
});

export function openConfirmDialog({
  title,
  message,
  sub = "",
  confirmLabel = "확인",
  tone = "danger",
  onConfirm = null,
}) {
  if (confirmDialog.open) {
    return Promise.resolve({ confirmed: false, result: null });
  }
  return new Promise((resolve) => {
    confirmDialogTitle.textContent = title;
    confirmDialogMessage.textContent = message;
    confirmDialogSub.textContent = sub;
    confirmDialogSub.hidden = !sub;
    confirmDialogOk.textContent = confirmLabel;
    confirmDialogOk.className = tone === "primary" ? "btn btn-primary" : "btn btn-danger-solid";
    setDialogError("");

    activeResolver = resolve;
    activeHandler = onConfirm;
    confirmDialog.showModal();
    confirmDialogCancel.focus();
  });
}
