const confirmDialog = document.getElementById("confirm-dialog");
const confirmDialogTitle = document.getElementById("confirm-dialog-title");
const confirmDialogMessage = document.getElementById("confirm-dialog-message");
const confirmDialogSub = document.getElementById("confirm-dialog-sub");
const confirmDialogOk = document.getElementById("confirm-dialog-ok");

export function openConfirmDialog({ title, message, sub = "", confirmLabel = "삭제" }) {
  if (confirmDialog.open) {
    return Promise.resolve(false);
  }
  return new Promise((resolve) => {
    confirmDialogTitle.textContent = title;
    confirmDialogMessage.textContent = message;
    confirmDialogSub.textContent = sub;
    confirmDialogSub.hidden = !sub;
    confirmDialogOk.textContent = confirmLabel;
    confirmDialog.returnValue = "";

    confirmDialog.addEventListener(
      "close",
      () => {
        const val = confirmDialog.returnValue;
        confirmDialog.returnValue = "";
        resolve(val === "confirm");
      },
      { once: true }
    );
    confirmDialog.showModal();
  });
}
