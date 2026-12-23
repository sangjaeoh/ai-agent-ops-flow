export function createIcon(symbolId, extraClass = "") {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", extraClass ? `icon ${extraClass}` : "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#${symbolId}`);
  svg.appendChild(use);
  return svg;
}

export function setIconHref(svgEl, symbolId) {
  const use = svgEl?.querySelector("use");
  if (use) {
    use.setAttribute("href", `#${symbolId}`);
  }
}

export function formatIsoDate(value) {
  if (!value) {
    return "-";
  }
  const str = String(value).trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(str)) {
    return str;
  }
  const date = new Date(str);
  if (Number.isNaN(date.getTime())) {
    return str;
  }
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, "0");
  const dd = String(date.getDate()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd}`;
}

export function formatDateTimeMin(value) {
  if (!value) {
    return "-";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return String(value);
  }
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, "0");
  const dd = String(date.getDate()).padStart(2, "0");
  const hh = String(date.getHours()).padStart(2, "0");
  const mi = String(date.getMinutes()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd} ${hh}:${mi}`;
}

export function formatShortTime(value) {
  if (!value) {
    return "-";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return String(value);
  }
  const mm = String(date.getMonth() + 1).padStart(2, "0");
  const dd = String(date.getDate()).padStart(2, "0");
  const hh = String(date.getHours()).padStart(2, "0");
  const mi = String(date.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

export function formatDateTimeSec(value) {
  if (!value) {
    return "-";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return String(value);
  }
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, "0");
  const dd = String(date.getDate()).padStart(2, "0");
  const hh = String(date.getHours()).padStart(2, "0");
  const mi = String(date.getMinutes()).padStart(2, "0");
  const ss = String(date.getSeconds()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd} ${hh}:${mi}:${ss}`;
}

export function showScopedBanner(container, dotEl, textEl, actionsEl, tone, message, buttons = []) {
  container.className = `strip-banner tone-${tone}`;
  container.setAttribute("role", tone === "error" || tone === "warn" ? "alert" : "status");
  if (dotEl) {
    dotEl.className =
      tone === "ok"
        ? "dot dot-ok"
        : tone === "warn"
          ? "dot dot-warn"
          : tone === "error"
            ? "dot dot-danger"
            : "dot";
  }
  textEl.textContent = message;
  actionsEl.replaceChildren();

  for (const spec of buttons) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = spec.className || "btn btn-secondary btn-xs";
    btn.textContent = spec.label;
    btn.addEventListener("click", spec.onClick);
    actionsEl.appendChild(btn);
  }

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "btn btn-ghost btn-xs";
  closeBtn.textContent = "닫기";
  closeBtn.addEventListener("click", () => {
    container.hidden = true;
  });
  actionsEl.appendChild(closeBtn);
  container.hidden = false;
}

export function renderErrorTableRow(tbody, colSpan, message, onRetry) {
  tbody.replaceChildren();
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = colSpan;
  td.className = "empty-cell";

  const wrap = document.createElement("div");
  wrap.className = "empty-error-wrap";

  const msgSpan = document.createElement("span");
  msgSpan.textContent = message;
  wrap.appendChild(msgSpan);

  if (typeof onRetry === "function") {
    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn btn-secondary btn-xs";
    retryBtn.textContent = "다시 시도";
    retryBtn.addEventListener("click", onRetry);
    wrap.appendChild(retryBtn);
  }

  td.appendChild(wrap);
  tr.appendChild(td);
  tbody.appendChild(tr);
}

export function installLightDismissFallback(doc = document) {
  if (typeof HTMLDialogElement === "undefined" || "closedBy" in HTMLDialogElement.prototype) {
    return;
  }
  const isOutside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of doc.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => {
      pressedOutside = isOutside(e, dialog);
    });
    dialog.addEventListener("pointerup", (e) => {
      if (pressedOutside && isOutside(e, dialog)) {
        dialog.close();
      }
    });
  }
}
