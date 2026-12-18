# Taxonomía de quejas (v1)

Clasifica el **motivo** de una reseña negativa (nota 1 a 3) a partir de su texto.
Una reseña puede tener **varias categorías** (ej. "llegó tarde y roto" = logística + logística/dañado).
Los subtipos se completan solo si el texto lo dice explícitamente.

| Categoría | Qué incluye | Subtipos |
|---|---|---|
| `logistica` | Todo lo que pasa entre que el vendedor despacha y el cliente recibe | `atraso`, `plazo_largo`, `no_llego`, `error_entrega`, `sin_seguimiento`, `danado` |
| `pedido_incorrecto` | Llegó algo distinto a lo comprado o incompleto | `producto_equivocado`, `faltan_piezas` |
| `producto` | El producto llegó, pero no satisface | `calidad`, `distinto_al_anuncio`, `no_funciona` |
| `atencion` | El vendedor o la plataforma no responde o resuelve mal | `sin_respuesta`, `cambio_devolucion` |
| `stock_cancelacion` | Vendieron sin stock o cancelaron el pedido | `sin_stock`, `cancelado` |
| `otro` | Precio, cobro, pago, o no hay una queja clara | `precio`, `pago`, `sin_queja_clara` |

## Criterios de borde

- **"Não recebi" (no recibí)** → `logistica/no_llego`, aunque la causa real pueda ser otra.
- **Llegó roto**: si el texto culpa al transporte o al embalaje → `logistica/danado`; si es un defecto de fábrica → `producto/no_funciona`.
- **Distinto al anuncio** (foto, medidas, material) → `producto/distinto_al_anuncio`; **otro producto** directamente → `pedido_incorrecto/producto_equivocado`.
- **Comentarios positivos con nota baja** ("todo bien", "ótimo") → `otro/sin_queja_clara`.
- **Anuncio con poca información** (pocas fotos, sin especificaciones), aunque el producto haya llegado bien → `producto/distinto_al_anuncio`.
- **Daño en el embalaje + falla del producto** → las dos etiquetas: `logistica/danado` y `producto/no_funciona`.

## Historial

- v1 (2026-12-18): primera versión. Revisión humana de 50 reseñas: 48/50 (96%) de acuerdo con Gemini. Los dos criterios de arriba salen de esos desacuerdos.
