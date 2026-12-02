const dialog = document.getElementById("confirm-delete");
document.getElementById("delete-report").addEventListener("click", () => dialog.showModal());
// Light dismiss for browsers without closedby support: a click on the backdrop targets the dialog itself.
dialog.addEventListener("click", (event) => {
  if (event.target === dialog) dialog.close("cancel");
});
// Escape closes a modal <dialog> natively (cancel event).
