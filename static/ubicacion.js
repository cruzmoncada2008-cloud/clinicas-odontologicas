// Al entrar (o crear la cuenta) el navegador puede decir dónde está el equipo, si la persona lo permite: así la
// bitácora anota el municipio real y no el que adivina la IP (muchos proveedores aparecen siempre en Managua).
// Solo se manda la posición redondeada a ~1 km; el servidor la cambia por el municipio más cercano y no la guarda.
// Si no hay permiso, no contesta o tarda, se entra igual y queda la ubicación aproximada por IP.
const formulario = document.querySelector("form[method=post]");
let pedida = false;

formulario?.addEventListener("submit", e => {
  if (pedida || !navigator.geolocation) return;  // la segunda vez (requestSubmit) se envía normal
  e.preventDefault();
  pedida = true;
  const boton = e.submitter;  // con requestSubmit va también su name/value (accion=crear, entrar...)
  boton?.classList.add("cargando");
  let enviado = false;
  const seguir = () => {
    if (enviado) return;
    enviado = true;
    boton?.classList.remove("cargando");  // envio-de-formularios.js lo vuelve a poner al enviar
    formulario.requestSubmit(boton);
  };
  // El tiempo de getCurrentPosition no corre mientras está abierto el aviso de permiso: si nadie contesta, se sigue
  const espera = setTimeout(seguir, 6000);
  navigator.geolocation.getCurrentPosition(p => {
    clearTimeout(espera);
    for (const [nombre, valor] of [["lat", p.coords.latitude], ["lon", p.coords.longitude]]) {
      const campo = Object.assign(document.createElement("input"), {type: "hidden", name: nombre, value: valor.toFixed(2)});
      formulario.append(campo);
    }
    seguir();
  }, () => { clearTimeout(espera); seguir(); }, {enableHighAccuracy: false, timeout: 5000, maximumAge: 600000});
});
