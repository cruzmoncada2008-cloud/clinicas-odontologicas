-- Modelo v17: los formatos en papel de la Facultad, pasados al sistema.
-- Lo corre crear_tablas en cada despliegue (y restaurar, después de esquema.sql y modelo-v16.sql): todo es
-- "si no existe" o "reemplazar", así que repetirlo no cambia nada ni borra datos.

-- ============ Estado de cuenta del estudiante (Cartera y Cobro) ============
-- Lo que se cobra va a la cuenta del ESTUDIANTE, como en el estado de cuenta de la UAM: cada práctica clínica
-- realizada y cada material entregado es una nota de débito (N/D) y cada pago en caja es un recibo oficial (ROC).

-- Precio del material: la proveeduría se lo vende al estudiante. La solicitud guarda el precio del día en que
-- se entregó (copia histórica A PROPÓSITO, como tratamientos.precio)
ALTER TABLE materiales ADD COLUMN IF NOT EXISTS precio numeric(10,2) NOT NULL DEFAULT 0 CHECK (precio >= 0);
ALTER TABLE solicitudes ADD COLUMN IF NOT EXISTS precio numeric(10,2) CHECK (precio >= 0);

-- Cada pago del estudiante en caja (ROC). No va contra una orden: abona a su saldo
CREATE TABLE IF NOT EXISTS abonos (
    id                serial PRIMARY KEY,
    estudiante_id     int NOT NULL REFERENCES cuentas (id) ON DELETE RESTRICT,
    numero            text NOT NULL UNIQUE,                        -- nº del recibo oficial de caja
    monto             numeric(10,2) NOT NULL CHECK (monto > 0),
    metodo_pago       text NOT NULL CHECK (metodo_pago IN ('efectivo', 'tarjeta', 'transferencia')),
    referencia        text,                                        -- nº de transferencia o voucher
    url               text,                                        -- foto del recibo, en el almacén privado
    registrado_por_id int REFERENCES cuentas (id) ON DELETE RESTRICT,   -- vacío en los pasados de recibos
    pagado_en         timestamptz NOT NULL DEFAULT now(),
    anulado_en        timestamptz,                                 -- un pago no se borra: se anula
    CHECK (metodo_pago = 'efectivo' OR referencia IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS abonos_estudiante_id_idx ON abonos (estudiante_id);
CREATE OR REPLACE TRIGGER rol_estudiante BEFORE INSERT OR UPDATE ON abonos
    FOR EACH ROW EXECUTE FUNCTION revisar_rol('estudiante_id', 'estudiante');

-- Los recibos de las órdenes por paciente (hasta la v16) pasan a ser abonos del estudiante en cuya hoja de
-- control iban (o, si no tenían, del estudiante a cargo del paciente). Las tablas ordenes y recibos se quedan
-- como historial; el sistema ya no las usa. Son datos que ya pasaron las reglas: no se revisan otra vez (una
-- cuenta desactivada después no debe detener el despliegue)
SELECT set_config('clinicas.restaurando', 'si', true);
INSERT INTO abonos (estudiante_id, numero, monto, metodo_pago, referencia, url, pagado_en, anulado_en)
SELECT coalesce(r.estudiante_id, p.estudiante_id), r.numero, r.monto, r.metodo_pago, r.referencia, r.url,
       r.pagado_en, r.anulado_en
FROM recibos r JOIN ordenes o ON o.id = r.orden_id JOIN pacientes p ON p.id = o.paciente_id
WHERE coalesce(r.estudiante_id, p.estudiante_id) IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM abonos a WHERE a.numero = r.numero);

-- Los movimientos de la cuenta de cada estudiante. No se guardan: salen de lo realizado, lo entregado y lo pagado.
-- El nº de documento sigue el de la UAM: C + nº del tratamiento (comprobante de práctica) y M + nº de la solicitud
DROP VIEW IF EXISTS movimientos_de_cuenta;
CREATE VIEW movimientos_de_cuenta AS
SELECT 'N/D'::text AS tipo, 'C' || lpad(t.id::text, 7, '0') AS documento, c.estudiante_id, c.inicio AS fecha,
       'Práctica clínica al paciente ' || p.nombre || coalesce(' · Exp# ' || nullif(p.expediente, ''), '')
       || ' · ' || a.nombre AS descripcion,
       t.precio - t.descuento_monto AS debito, 0::numeric(10,2) AS credito, t.id AS tratamiento_id,
       NULL::int AS abono_id
FROM tratamientos t
JOIN citas c ON c.id = t.cita_id
JOIN pacientes p ON p.id = t.paciente_id
JOIN tarifario a ON a.id = t.tarifario_id
UNION ALL
SELECT 'N/D', 'M' || lpad(s.id::text, 7, '0'), s.estudiante_id, mv.creado_en,
       'Venta de material de clínicas · ' || s.cantidad || ' ' || m.unidad || ' de ' || m.nombre,
       s.precio * s.cantidad, 0, NULL, NULL
FROM solicitudes s
JOIN movimientos_inventario mv ON mv.solicitud_id = s.id
JOIN materiales m ON m.id = s.material_id
WHERE s.precio > 0
UNION ALL
SELECT 'ROC', a.numero, a.estudiante_id, a.pagado_en, 'Pago a clínicas', 0, a.monto, NULL, a.id
FROM abonos a
WHERE a.anulado_en IS NULL;

-- ============ Entrega y control de requisitos ============

-- Firma del docente sobre un tratamiento ya realizado: es la columna "Firma del docente" del formato de requisitos
ALTER TABLE tratamientos ADD COLUMN IF NOT EXISTS verificado_por_id int REFERENCES cuentas (id) ON DELETE RESTRICT;
CREATE INDEX IF NOT EXISTS tratamientos_verificado_por_id_idx ON tratamientos (verificado_por_id);
CREATE OR REPLACE TRIGGER rol_verificado BEFORE INSERT OR UPDATE ON tratamientos
    FOR EACH ROW EXECUTE FUNCTION revisar_rol('verificado_por_id', 'profesor');
-- Lo que el docente ya firmó en los recibos de la hoja de control vieja queda firmado en sus tratamientos
UPDATE tratamientos t SET verificado_por_id = r.firmado_por_id
FROM recibos r
WHERE r.orden_id = t.orden_id AND r.firmado_por_id IS NOT NULL AND r.anulado_en IS NULL
  AND t.cita_id IS NOT NULL AND t.verificado_por_id IS NULL;
SELECT set_config('clinicas.restaurando', '', true);

-- Asignatura clínica del grupo (una de las áreas del tarifario) y unidad dental de cada estudiante en el grupo
ALTER TABLE clases ADD COLUMN IF NOT EXISTS area text NOT NULL DEFAULT '';
ALTER TABLE inscripciones ADD COLUMN IF NOT EXISTS sala_id int REFERENCES salas (id) ON DELETE SET NULL;

-- ============ Odontograma UAM-F0-001 ============
-- Los estados nuevos del diente (pilar de puente, mantenedor y espacio) están en la regla de modelo-v16.sql, que
-- corre antes y la vuelve a poner en cada despliegue.

-- Rojo o azul, como en el papel: necesidad (rojo) o trabajo ya efectuado (azul). Así un diente ausente sin hacer es
-- el que falta reponer y hecho es el diente repuesto; una extracción sin hacer es la indicada y hecha, la efectuada
ALTER TABLE dientes ADD COLUMN IF NOT EXISTS hecho boolean NOT NULL DEFAULT false;
-- Las abreviaturas del modelo de la Facultad que van en el recuadro del diente (Ag, Co, Tc...)
ALTER TABLE dientes ADD COLUMN IF NOT EXISTS abreviaturas text[] NOT NULL DEFAULT '{}';
-- El odontograma inicial: lo que había la primera vez que el profesor lo aprobó (dientes y caras). El vigente es
-- el de tratamiento. Y las observaciones del formato
ALTER TABLE pacientes ADD COLUMN IF NOT EXISTS odonto_inicial jsonb;
ALTER TABLE pacientes ADD COLUMN IF NOT EXISTS odonto_observaciones text NOT NULL DEFAULT '';

-- ============ Periodontograma: dos exámenes con fecha y la hoja 2 ============
-- El papel tiene dos tomas con su fecha (el examen inicial y la reevaluación): cada fila es de un examen
ALTER TABLE periodonto ADD COLUMN IF NOT EXISTS examen smallint NOT NULL DEFAULT 1 CHECK (examen IN (1, 2));
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'periodonto'::regclass AND contype = 'p'
                   AND cardinality(conkey) = 3) THEN
        ALTER TABLE periodonto DROP CONSTRAINT periodonto_pkey;
        ALTER TABLE periodonto ADD PRIMARY KEY (paciente_id, diente, examen);
    END IF;
END $$;
-- La simbología del papel por diente: impactación de alimentos (↓) y contacto abierto (//)
ALTER TABLE periodonto ADD COLUMN IF NOT EXISTS impactacion boolean NOT NULL DEFAULT false;
ALTER TABLE periodonto ADD COLUMN IF NOT EXISTS contacto_abierto boolean NOT NULL DEFAULT false;
-- La fecha de cada examen y la hoja 2 (encías, área vestibular, cálculo, hallazgos radiográficos, diagnóstico y
-- pronóstico): lo marcado de cada grupo, que el programa valida contra sus listas
ALTER TABLE pacientes ADD COLUMN IF NOT EXISTS perio_fecha_1 date;
ALTER TABLE pacientes ADD COLUMN IF NOT EXISTS perio_fecha_2 date;
ALTER TABLE pacientes ADD COLUMN IF NOT EXISTS perio_examen jsonb NOT NULL DEFAULT '{}';

-- ============ Evaluación académica por cortes ============
-- La "bitácora de evaluación académica" del papel: tres cortes por estudiante en cada grupo (asignatura), cada uno
-- con su requisito o entregable, la fecha en que lo cumplió, la nota y la firma del docente
CREATE TABLE IF NOT EXISTS cortes (
    estudiante_id   int NOT NULL,
    clase_id        int NOT NULL,
    corte           smallint NOT NULL CHECK (corte BETWEEN 1 AND 3),
    requisito       text NOT NULL DEFAULT '',
    cumplido_en     date,
    nota            numeric(5,2) CHECK (nota BETWEEN 0 AND 100),
    firmado_por_id  int REFERENCES cuentas (id) ON DELETE RESTRICT,
    firmado_en      timestamptz,
    PRIMARY KEY (estudiante_id, clase_id, corte),
    -- solo de un estudiante inscrito en ese grupo; si sale del grupo, se van sus cortes
    FOREIGN KEY (estudiante_id, clase_id) REFERENCES inscripciones (estudiante_id, clase_id) ON DELETE CASCADE,
    CHECK ((firmado_por_id IS NULL) = (firmado_en IS NULL))
);
CREATE INDEX IF NOT EXISTS cortes_clase_id_idx ON cortes (clase_id);
CREATE INDEX IF NOT EXISTS cortes_firmado_por_id_idx ON cortes (firmado_por_id);
CREATE OR REPLACE TRIGGER rol_firmado BEFORE INSERT OR UPDATE ON cortes
    FOR EACH ROW EXECUTE FUNCTION revisar_rol('firmado_por_id', 'profesor');
-- Observaciones y anotaciones adicionales del docente en la evaluación del estudiante en el grupo
ALTER TABLE inscripciones ADD COLUMN IF NOT EXISTS observaciones text NOT NULL DEFAULT '';

-- ============ Periodontograma idéntico a la hoja: una casilla por cara ============
-- La hoja tiene una casilla por diente en cada cara (facial y palatina o lingual): el nivel de inserción (NI), la
-- bolsa (Bol, con un círculo si sangra al sondeo) y el margen gingival (MG). Cada arreglo es [facial, palatina/lingual]
ALTER TABLE periodonto ADD COLUMN IF NOT EXISTS nivel smallint[]
    CHECK (nivel IS NULL OR (cardinality(nivel) = 2 AND -15 <= ALL (nivel) AND 30 >= ALL (nivel)));
ALTER TABLE periodonto ADD COLUMN IF NOT EXISTS bolsa smallint[]
    CHECK (bolsa IS NULL OR (cardinality(bolsa) = 2 AND 0 <= ALL (bolsa) AND 15 >= ALL (bolsa)));
ALTER TABLE periodonto ADD COLUMN IF NOT EXISTS mg smallint[]
    CHECK (mg IS NULL OR (cardinality(mg) = 2 AND -15 <= ALL (mg) AND 15 >= ALL (mg)));
ALTER TABLE periodonto ADD COLUMN IF NOT EXISTS sangra boolean[] CHECK (sangra IS NULL OR cardinality(sangra) = 2);
-- Lo anotado antes con 3 sitios por cara pasa a una casilla: la bolsa más profunda de la cara, el margen de ese
-- sitio, si sangró alguno, y el NI = bolsa - margen. Las columnas de 6 sitios se quedan como historial, sin uso
UPDATE periodonto SET
    bolsa = ARRAY[(SELECT max(s) FROM unnest(sondaje[1:3]) s), (SELECT max(s) FROM unnest(sondaje[4:6]) s)],
    mg = ARRAY[(SELECT m FROM unnest(sondaje[1:3], margen[1:3]) u(s, m) ORDER BY s DESC NULLS LAST LIMIT 1),
               (SELECT m FROM unnest(sondaje[4:6], margen[4:6]) u(s, m) ORDER BY s DESC NULLS LAST LIMIT 1)],
    sangra = ARRAY[coalesce(true = ANY (sangrado[1:3]), false), coalesce(true = ANY (sangrado[4:6]), false)]
WHERE bolsa IS NULL AND sondaje IS NOT NULL;
UPDATE periodonto SET nivel = ARRAY[bolsa[1] - coalesce(mg[1], 0), bolsa[2] - coalesce(mg[2], 0)]
WHERE nivel IS NULL AND bolsa IS NOT NULL;
ALTER TABLE periodonto ALTER COLUMN sondaje DROP NOT NULL, ALTER COLUMN margen DROP NOT NULL,
                       ALTER COLUMN sangrado DROP NOT NULL, ALTER COLUMN placa DROP NOT NULL;

-- ============ Comentarios sobre el sistema ============
-- Lo que estudiantes y profesores reportan para mejorar el sistema (antes iba a un formulario de Google): una
-- falla, una sugerencia o una duda, en qué pantalla, con una captura opcional y cómo calificarían el sistema. La
-- Facultad lo atiende y responde; quien lo envió ve la respuesta
CREATE TABLE IF NOT EXISTS comentarios (
    id               serial PRIMARY KEY,
    cuenta_id        int NOT NULL REFERENCES cuentas (id) ON DELETE RESTRICT,
    tipo             text NOT NULL CHECK (tipo IN ('falla', 'sugerencia', 'duda')),
    pantalla         text NOT NULL DEFAULT '',
    texto            text NOT NULL CHECK (texto <> ''),
    calificacion     smallint CHECK (calificacion BETWEEN 1 AND 5),
    url              text,                                       -- captura, en el almacén privado
    creado_en        timestamptz NOT NULL DEFAULT now(),
    respuesta        text NOT NULL DEFAULT '',
    atendido_por_id  int REFERENCES cuentas (id) ON DELETE RESTRICT,
    atendido_en      timestamptz,
    CHECK ((atendido_por_id IS NULL) = (atendido_en IS NULL))
);
CREATE INDEX IF NOT EXISTS comentarios_cuenta_id_idx ON comentarios (cuenta_id);
CREATE INDEX IF NOT EXISTS comentarios_atendido_por_id_idx ON comentarios (atendido_por_id);
CREATE OR REPLACE TRIGGER rol_atendido BEFORE INSERT OR UPDATE ON comentarios
    FOR EACH ROW EXECUTE FUNCTION revisar_rol('atendido_por_id', 'facultad');
