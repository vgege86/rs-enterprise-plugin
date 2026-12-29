# Datos de demo — `/rs-demos`

> Desde la 3.36.0. Agente `agents/rs-demos.md`, tool `generate_demo_sql` (`scripts/demo_sql.py`),
> tests `tests/test_demo_sql.py`.

## La garantía

Los scripts se pueden ejecutar todas las veces que haga falta y **la limpieza borra únicamente los
datos que el propio lote insertó**. Nunca toca datos preexistentes.

| Paso | Qué hace |
|---|---|
| 0. Tabla de control | Crea `RS_DEMO_REGISTRO (LOTE, TABLA, CLAVE, FECHA_ALTA)` si no existe. En Oracle va fuera de la transacción (un `CREATE TABLE` confirma lo pendiente). |
| 1. Guarda | Aborta **sin tocar nada** si el lote tiene filas registradas en tablas que ya no están en la especificación, o si alguna clave de la demo existe en la BD y no está registrada para el lote (un dato preexistente con la misma clave). |
| 2. Limpieza | De hijas a padres: `DELETE` solo de las filas cuya clave está en `RS_DEMO_REGISTRO` para el lote; después borra esas entradas del registro. |
| 3. Carga | De padres a hijas: `INSERT` de cada fila y su entrada en el registro. |

Todo en **una transacción** (SQL Server: `SET XACT_ABORT ON` + `BEGIN TRAN`; Oracle:
`WHENEVER SQLERROR EXIT FAILURE ROLLBACK`): o se aplica entero o no se aplica nada.

⛔ Nunca `TRUNCATE`, nunca un `DELETE` sin la condición del registro, nunca `ON DELETE CASCADE`. Si
durante la demo alguien creó filas que cuelgan de los datos de demo, la limpieza falla por clave ajena,
hace rollback y lo dice: esas filas no las insertó el lote y no se borran.

Lo que el patrón **no** cubre (el agente lo avisa en el diseño):
- Filas que escriben los **triggers** al insertar (auditoría, saldos): no las registra el lote.
- Una fila del lote **borrada a mano** cuya clave se reutilizó después para un dato real: el registro
  seguiría apuntándola. Por eso las claves van en un rango alto reservado al lote.

## Ficheros

En `C:\AIS\<proyecto>\scripts\demos\<lote>\` (raíz con `RS_AIS_ROOT`):

| Fichero | Para qué |
|---|---|
| `cargar-<lote>-sqlserver.sql`, `cargar-<lote>-oracle.sql` | Guarda + limpieza + carga |
| `limpiar-<lote>-sqlserver.sql`, `limpiar-<lote>-oracle.sql` | Solo limpieza, para retirar la demo |
| `<lote>.json` | Especificación normalizada (regenerar o ampliar) |
| `README.md` | Orden de ejecución, qué toca y qué hacer si falla |

⛔ `scripts\demos\` no es entregable: los hooks que adjuntan a Mantis/Jira lo rechazan
(`Test-RsScriptDesarrollo`, `hooks/lib-entrega.ps1`) y `rs-actualizador`/`rs-instalador` no lo recogen.

## Especificación

```json
{
  "lote": "demo-cobros",
  "descripcion": "Cobros: 3 clientes morosos, uno con plan de pagos",
  "esquema": { "sqlserver": "dbo", "oracle": "" },
  "tablas": [
    {
      "nombre": "RCLIENTES",
      "clave": ["CLID"],
      "identity": true,
      "columnas": { "CLID": "numero", "CLNOMBRE": "texto", "PROVID": "numero", "CLALTA": "fechahora" },
      "filas": [
        { "CLID": 9000001, "CLNOMBRE": "Cliente Demo 1", "PROVID": 28, "CLALTA": "2026-01-15 10:00:00" }
      ]
    },
    {
      "nombre": "RRECIBOS",
      "clave": ["REID"],
      "depende_de": ["RCLIENTES"],
      "columnas": { "REID": "numero", "CLID": "numero", "REIMPORTE": "numero", "REFECHA": "fecha" },
      "filas": [ { "REID": 9100001, "CLID": 9000001, "REIMPORTE": "125.50", "REFECHA": "2026-11-03" } ]
    }
  ]
}
```

| Campo | Regla |
|---|---|
| `lote` | Obligatorio. Letras, dígitos, `-`, `_`; hasta 64. Sin nombres de cliente. |
| `esquema` | Opcional, por motor. Vacío = esquema por defecto de la conexión. |
| `tablas[].nombre` | Tabla destino. No puede ser `RS_DEMO_REGISTRO`. |
| `tablas[].clave` | Columnas de la PK. Tipo `numero` (entero) o `texto` (sin `|` ni espacios al principio o al final). |
| `tablas[].columnas` | `{COLUMNA: tipo}` con tipo `numero`, `texto`, `fecha` (`AAAA-MM-DD`), `fechahora` (`AAAA-MM-DD HH:MM:SS`) o `binario` (hexadecimal). Solo las que se insertan. |
| `tablas[].filas` | Valores por columna; `null` = `NULL`. Máximo 5000 por tabla. Textos hasta 4000 caracteres. |
| `tablas[].identity` | `true` si la clave es autonumérica en SQL Server (`IDENTITY_INSERT`). |
| `tablas[].depende_de` | Tablas **de la especificación** que deben insertarse antes. Las tablas preexistentes (catálogos) no se declaran: se referencian por su clave real y no se tocan. |

El orden de inserción sale de `depende_de`; el de limpieza es el inverso. Una dependencia circular o
hacia una tabla que no está en la especificación es un error.

## Cambiar una demo ya cargada

- Cambiar filas o claves de una tabla que sigue en la especificación: regenerar y ejecutar `cargar-*`;
  la limpieza retira también las filas registradas de la versión anterior.
- Quitar una tabla de la especificación: ejecutar antes el `limpiar-*` de la versión anterior; si no,
  la guarda del nuevo `cargar-*` aborta.
