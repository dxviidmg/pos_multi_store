# Casos de uso: ventas, apartados, caja y stock

Describe cómo se registran y se reportan los cuatro casos de cobro. Cada afirmación está verificada contra el código (`sales/views.py`, `sales/cash_summary_utils.py`) y cubierta por pruebas en `sales/tests.py`.

## Reglas generales

1. **El dinero cuenta en el día en que se cobró.** Cada abono o pago es un `Payment` con su propia fecha. El corte de caja de un día suma los pagos de ese día, sin importar cuándo se creó la venta.
2. **La venta cuenta en el día en que se creó.** El conteo de ventas, la ganancia, los listados y los tableros usan `Sale.created_at`.
3. **El stock sale cuando la venta se concreta.** Una venta normal descuenta el stock al crearse. Un apartado no lo descuenta: lo descuenta el día en que se liquida. Cada descuento genera un `StoreProductLog` (acción `S`, movimiento `VE`) con la fecha de ese día.
4. **Mientras un apartado está en curso**, su stock queda reservado: baja el stock disponible para otras ventas, pero no el stock físico.
5. **Un apartado en curso no es una venta.** No cuenta en "Número de ventas", ganancias, tableros ni corte por departamento. Cuenta en "Apartados realizados" del día en que se creó.
6. **Las fechas usan la zona horaria local** del servidor, no UTC.

## Validaciones al registrar

| Operación | Regla | Si no se cumple |
|---|---|---|
| Crear venta (`POST /api/sale/`) | Los pagos suman exactamente el total | 400, no se crea nada |
| Crear venta | Cada pago tiene monto mayor a 0 y método válido (`EF`, `TA`, `TR`) | 400 |
| Crear venta o apartado | Hay productos y la cantidad de cada uno es mayor a 0 | 400 |
| Crear venta o apartado | Hay stock disponible suficiente | 400, no se crea nada |
| Crear venta o apartado | No es duplicada (misma cantidad total en menos de 2 segundos) | 409 |
| Crear apartado | Abono inicial mayor a 0 y menor al total | 400 |
| Abonar apartado (`PATCH /api/sale/{id}/`) | El apartado está en curso y no cancelado | 400 |
| Abonar sin liquidar | El abono es menor a lo que falta | 400 |
| Liquidar | El pago es exactamente lo que falta | 400 |

Cuando falla una validación no se guarda venta, pago, stock ni log: todo ocurre en una sola transacción.

## Caso 1. Venta con un solo pago

Ejemplo: venta de 100, pagada en efectivo, hoy.

| Qué | Resultado |
|---|---|
| Pago | 1 `Payment` de 100, con fecha de hoy |
| Stock | Se descuenta al momento; log `S/VE` de hoy |
| Corte de hoy | "Total vendido" 100, "Total del día" 100, "Número de ventas" +1 |

## Caso 2. Venta con dos o más pagos (pago mixto)

Ejemplo: venta de 100 pagada con 60 en efectivo y 40 con tarjeta, hoy.

| Qué | Resultado |
|---|---|
| Pagos | 2 `Payment` (60 y 40) con fecha de hoy; deben sumar 100 |
| Referencia | Se guarda en los pagos que no son efectivo |
| Stock | Se descuenta al momento; un log por producto |
| Corte de hoy | Efectivo 60, Tarjeta 40, "Total vendido" 100, "Número de ventas" +1 |

## Caso 3. Apartado de ayer liquidado hoy

Ejemplo: apartado de 100. Ayer abonaron 40; hoy pagan los 60 restantes.

| Día | Evento | Stock | Corte de caja |
|---|---|---|---|
| Ayer | Se crea el apartado con abono de 40 | Sin cambio; queda reservado | "Total apartado" 40; "Apartados realizados" +1 |
| Hoy | `PATCH /api/sale/{id}/` con pago de 60 y `reservation_in_progress: false` | Baja la cantidad; log `S/VE` de hoy; deja de estar reservado | "Total apartado" 60; "Total del día" 60 |

Después de liquidar, el apartado se cuenta como venta en el corte de **ayer** ("Número de ventas" +1, "Apartados realizados" −1) y su ganancia también se cuenta ayer. El corte de hoy solo recibe el dinero de hoy.

## Caso 4. Apartado con un abono intermedio

Ejemplo: venta de 100. Antier abonaron 40, ayer 30 y hoy liquidan con 30.

| Día | Evento | Stock | Corte de caja |
|---|---|---|---|
| Antier | Se crea el apartado con abono de 40 | Sin cambio; reservado | "Total apartado" 40; "Apartados realizados" +1 |
| Ayer | Abono de 30 (`reservation_in_progress: true`) | Sin cambio; reservado | "Total apartado" 30 |
| Hoy | Pago de 30 que liquida | Baja la cantidad; log `S/VE` de hoy | "Total apartado" 30; "Total del día" 30 |

La venta de 100 aparece en el corte de **antier** como venta, y la ganancia se atribuye a antier. El stock sale hoy. Cada corte suma solo los pagos de su día: 40, 30 y 30.

## Qué ve cada reporte

| Reporte | Criterio de fecha |
|---|---|
| Corte de caja (`GET /api/cash/summary/?date=`): métodos de pago, "Total vendido", "Total apartado", "Total del día" | Fecha del pago |
| Corte de caja: "Número de ventas", "Total de ganancias", "Ventas canceladas" | Fecha de creación de la venta |
| Corte de caja: "Apartados realizados" | Fecha de creación del apartado que sigue en curso |
| Corte de caja de varias tiendas (`/api/stores-cash-summary/`) | Igual que el corte por tienda |
| Corte por departamento | Total de productos y ganancia por fecha de creación de la venta (`precio × cantidad`); pagos por método por fecha del pago |
| Tableros (ventas, cancelaciones, productos, departamento) | Fecha de creación de la venta; excluyen apartados en curso |
| Listado de ventas (`GET /api/sale/?date=`) | Fecha de creación; los apartados en curso se piden con `reservation_in_progress=true` |
| Historial de stock (`StoreProductLog`) | Fecha del movimiento: la de la liquidación en un apartado |

## Cancelaciones y devoluciones

- **Quién puede cancelar o devolver** (`POST /api/sales/cancel/`): el owner puede hacerlo en cualquier sucursal de su negocio. Encargados y vendedores solo en la sucursal a la que pertenecen. En cualquier otro caso responde 403.
- **Qué importa es el dinero.** Los conteos y la ganancia del día original cambian al cancelar, pero los cobros de ese día no se alteran.
- El dinero ya cobrado en días anteriores no se borra de su corte. Al cancelar, el sistema registra una salida de caja de hoy con concepto `Devolución venta #N` o `Devolución apartado #N`. El corte la usa para seguir contando esos pagos en su día original.
- Los pagos cobrados hoy en una venta cancelada hoy no cuentan, y no generan salida de caja.
- Cancelar un apartado en curso no mueve stock, porque nunca se descontó. Cancelar un apartado ya liquidado regresa el stock con un log `E/DE`.

## Nota de diseño

Al liquidar un apartado, `sale_type` conserva el valor `A`. Por eso el último pago aparece en "Total apartado" del día de la liquidación. Cambiarlo a `V` movería los abonos anteriores de columna en cortes de días pasados, así que se mantiene.
