-- Modelo v16: odontograma por caras, periodontograma con su revisión y subgrupos de los grupos.
-- Lo corre crear_tablas en cada despliegue (y restaurar, después de esquema.sql): todo es "si no existe" o
-- "reemplazar", así que repetirlo no cambia nada ni borra datos.

-- Dos estados más del diente entero: implante y fractura (y los del odontograma UAM-F0-001 de la v17: pilar de
-- puente, soporte de mantenedor de espacio y espacio a mantener). Se quita la regla vieja, se llame como se llame
DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT conname FROM pg_constraint WHERE conrelid = 'dientes'::regclass AND contype = 'c'
             AND pg_get_constraintdef(oid) LIKE '%estado%' LOOP
        EXECUTE format('ALTER TABLE dientes DROP CONSTRAINT %I', r.conname);
    END LOOP;
END $$;
ALTER TABLE dientes ADD CONSTRAINT dientes_estado_check CHECK (estado IN
    ('sano', 'caries', 'obturado', 'corona', 'endodoncia', 'ausente', 'extraccion', 'implante', 'fractura',
     'pilar_puente', 'mantenedor', 'espacio'));

-- Lo hallado en cada cara del diente. Cuelga del diente del odontograma: mismo paciente, mismo diente
CREATE TABLE IF NOT EXISTS caras (
    paciente_id  int NOT NULL,
    diente       smallint NOT NULL,
    cara         text NOT NULL CHECK (cara IN ('oclusal', 'mesial', 'distal', 'vestibular', 'lingual')),
    hallazgo     text NOT NULL CHECK (hallazgo IN ('caries', 'obturado', 'sellante')),
    PRIMARY KEY (paciente_id, diente, cara),
    FOREIGN KEY (paciente_id, diente) REFERENCES dientes (paciente_id, diente) ON DELETE CASCADE
);

-- Periodontograma: una fila por diente permanente, con sus 6 sitios en este orden:
--   0-2 vestibular (distal, centro, mesial) y 3-5 lingual o palatino (distal, centro, mesial).
-- margen = de la unión amelocementaria al margen de la encía; negativo si hay recesión.
-- Nivel de inserción clínica (NIC) = sondaje - margen. Un sitio sin medir queda NULL
CREATE TABLE IF NOT EXISTS periodonto (
    paciente_id  int NOT NULL REFERENCES pacientes (id) ON DELETE CASCADE,
    diente       smallint NOT NULL CHECK (diente / 10 BETWEEN 1 AND 4 AND diente % 10 BETWEEN 1 AND 8),
    movilidad    smallint CHECK (movilidad BETWEEN 0 AND 3),
    furca        smallint CHECK (furca BETWEEN 1 AND 3),
    sondaje      smallint[] NOT NULL CHECK (cardinality(sondaje) = 6 AND 0 <= ALL (sondaje) AND 15 >= ALL (sondaje)),
    margen       smallint[] NOT NULL CHECK (cardinality(margen) = 6 AND -15 <= ALL (margen) AND 15 >= ALL (margen)),
    sangrado     boolean[] NOT NULL CHECK (cardinality(sangrado) = 6),
    placa        boolean[] NOT NULL CHECK (cardinality(placa) = 6),
    actualizado_en timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (paciente_id, diente)
);

-- Revisión propia del periodontograma: el estudiante la pide con al menos una foto del paciente y el
-- profesor la aprueba o la devuelve con lo que hay que corregir (como el odontograma, que ya no pide foto)
ALTER TABLE pacientes
    ADD COLUMN IF NOT EXISTS perio_revision   text NOT NULL DEFAULT '' CHECK (perio_revision IN ('', 'pedida', 'aprobada', 'devuelta')),
    ADD COLUMN IF NOT EXISTS perio_revisor_id int REFERENCES cuentas (id) ON DELETE RESTRICT,
    ADD COLUMN IF NOT EXISTS perio_nota       text NOT NULL DEFAULT '';

-- Subgrupos: en las clínicas un grupo (unos 30 estudiantes) se divide en subgrupos de 7 u 8, cada uno a
-- cargo de un profesor. Los arma la Facultad y reparte en ellos a los estudiantes del grupo
CREATE TABLE IF NOT EXISTS subgrupos (
    id           serial PRIMARY KEY,
    clase_id     int NOT NULL REFERENCES clases (id) ON DELETE CASCADE,
    nombre       text NOT NULL,
    profesor_id  int NOT NULL REFERENCES cuentas (id) ON DELETE RESTRICT,
    creado_en    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (clase_id, nombre),
    UNIQUE (id, clase_id)               -- para que cada estudiante quede en un subgrupo DE SU grupo
);
CREATE OR REPLACE TRIGGER rol_profesor BEFORE INSERT OR UPDATE ON subgrupos
    FOR EACH ROW EXECUTE FUNCTION revisar_rol('profesor_id', 'profesor');

-- El subgrupo del estudiante en cada grupo en que está inscrito (vacío = todavía sin subgrupo)
ALTER TABLE inscripciones ADD COLUMN IF NOT EXISTS subgrupo_id int;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'inscripciones_subgrupo_fk') THEN
        ALTER TABLE inscripciones ADD CONSTRAINT inscripciones_subgrupo_fk FOREIGN KEY (subgrupo_id, clase_id)
            REFERENCES subgrupos (id, clase_id) ON DELETE SET NULL (subgrupo_id);
    END IF;
END $$;

-- El profesor supervisa al estudiante si es el titular de uno de sus grupos o el profesor de su subgrupo.
-- Todas las aprobaciones (pacientes, citas, tratamientos, recibos) pasan por esta función
CREATE OR REPLACE FUNCTION es_profesor_de(p_profesor int, p_estudiante int) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM inscripciones i JOIN clases c ON c.id = i.clase_id
                   LEFT JOIN subgrupos s ON s.id = i.subgrupo_id
                   WHERE i.estudiante_id = p_estudiante AND p_profesor IN (c.profesor_id, s.profesor_id))
$$;

-- Seguridad de las cuentas. debe_cambiar_clave: la contraseña se la puso la Facultad y la persona la cambia al
-- entrar. sesion_version: sube cada vez que cambia la contraseña, y las sesiones abiertas con la version anterior
-- dejan de valer (asi se cierran las demas sesiones de esa cuenta)
ALTER TABLE cuentas ADD COLUMN IF NOT EXISTS debe_cambiar_clave boolean NOT NULL DEFAULT false;
ALTER TABLE cuentas ADD COLUMN IF NOT EXISTS sesion_version int NOT NULL DEFAULT 0;
