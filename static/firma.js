// Firma del consentimiento informado: el paciente firma con el dedo o el mouse sobre el lienzo
const lienzo = document.getElementById("lienzo-firma"), pluma = lienzo.getContext("2d");
let dibujando = false, hayTrazo = false;
pluma.lineWidth = 2.5; pluma.lineCap = "round"; pluma.strokeStyle = "#1b2a3a";

// El lienzo se dibuja a 600x180 aunque en pantalla se vea mas angosto
function punto(e) {
  const caja = lienzo.getBoundingClientRect();
  return [(e.clientX - caja.left) * lienzo.width / caja.width,
          (e.clientY - caja.top) * lienzo.height / caja.height];
}
lienzo.addEventListener("pointerdown", e => {
  dibujando = true; lienzo.setPointerCapture(e.pointerId);
  pluma.beginPath(); pluma.moveTo(...punto(e));
});
lienzo.addEventListener("pointermove", e => {
  if (!dibujando) return;
  pluma.lineTo(...punto(e)); pluma.stroke(); hayTrazo = true;
});
lienzo.addEventListener("pointerup", () => { dibujando = false; });
document.getElementById("borrar-firma").addEventListener("click", () => {
  pluma.clearRect(0, 0, lienzo.width, lienzo.height); hayTrazo = false;
});
// Si no hay trazo se manda vacio y el servidor avisa que falta la firma
document.getElementById("form-firma").addEventListener("submit", () => {
  document.getElementById("firma-dato").value = hayTrazo ? lienzo.toDataURL("image/png") : "";
});
