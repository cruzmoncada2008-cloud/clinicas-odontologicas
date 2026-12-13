// Al enviar un formulario, el botón que se tocó muestra que está cargando y el formulario no se envía dos veces.
// El botón no se desactiva: si tiene name/value (por ejemplo accion=aprobar) el navegador dejaría de mandarlo.
document.addEventListener("submit", e => {
  const f = e.target;
  if (e.defaultPrevented) return;
  if (f.getAttribute("aria-busy") === "true") return e.preventDefault();
  f.setAttribute("aria-busy", "true");
  (e.submitter || f.querySelector("button:not([type=button])"))?.classList.add("cargando");
});
// Al volver con Atrás el navegador puede mostrar la página tal como quedó, todavía cargando
addEventListener("pageshow", e => {
  if (!e.persisted) return;
  document.querySelectorAll("form[aria-busy]").forEach(f => f.removeAttribute("aria-busy"));
  document.querySelectorAll(".cargando").forEach(b => b.classList.remove("cargando"));
});
// Un <select data-enviar> manda su formulario al elegir (la página no lleva JavaScript escrito en el HTML: la
// política de seguridad, CSP, solo deja correr los archivos de static/)
document.addEventListener("change", e => {
  if (e.target.matches("select[data-enviar]")) e.target.form.submit();
});
// Un botón con data-imprimir abre la ventana de impresión (los formatos de la Facultad se imprimen)
document.addEventListener("click", e => {
  if (e.target.closest("[data-imprimir]")) print();
});
// En el celular cada fila de una tabla se ve como una tarjeta: cada celda lleva el nombre de su columna
for (const t of document.querySelectorAll("table:has(thead)")) {
  const titulos = [...t.querySelectorAll("thead th")].map(th => th.textContent.trim());
  for (const tr of t.tBodies[0]?.rows ?? []) [...tr.cells].forEach((td, i) => td.dataset.label = titulos[i] ?? "");
}
