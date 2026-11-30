# simple-vwap-slippage

Un servidor MCP que **valora una orden a mercado contra el libro de órdenes spot de Bybit en vivo** y te dice lo que costará de verdad.

Pide «comprar 250 000 USDT de BTC» y obtendrás el precio medio ponderado por volumen, el deslizamiento en puntos básicos frente al mejor precio de venta, cuántos niveles del libro consume, si hay profundidad suficiente y el precio límite con el que se ejecutaría. Pide varios tamaños a la vez y obtendrás una curva de deslizamiento medida sobre una única instantánea, de modo que los números sí son comparables.

Sin clave de API. Sin cuenta. Nunca se envía una orden: todas las herramientas son de solo lectura.

```
get_order_book           la escalera, el diferencial y la profundidad en reposo
quote_market_order       VWAP y deslizamiento de una orden a mercado
get_slippage_curve       la misma orden con varios tamaños, una instantánea
check_order_constraints  las reglas publicadas del par, aplicadas
search_symbols           encontrar un par listado y sus reglas
```

**Otros idiomas:** [English](README.md) · [Русский](README.ru.md)

---

## Para qué sirve

El diferencial no es el coste de una operación: es solo el coste de su *primera* fracción. Un modelo que dice «BTC cuesta 60 785,7» se equivoca en cuanto quieres comprar más de lo que hay en un nivel, y no hay forma de saber cuánto se equivoca sin recorrer el libro.

Este servidor lo recorre. Para la instantánea siguiente (BTC/USDT en el spot de Bybit, 200 niveles por lado):

| Tamaño de la orden | VWAP | Deslizamiento vs. el mejor precio | Niveles consumidos |
| ---: | ---: | ---: | ---: |
| 1 000 USDT | 60 785,700000 | 0,0000 pb | 1 |
| 100 000 USDT | 60 786,548708 | 0,1396 pb | 7 |
| 1 000 000 USDT | 60 798,018536 | 2,0266 pb | 61 |

Tres órdenes de magnitud de tamaño y aún menos de dos puntos y medio básicos, porque BTC/USDT es uno de los libros más profundos del mercado cripto. Haz la misma tabla con una altcoin pequeña y la tercera fila estará en decenas de puntos básicos. Ese es justo el número que conviene conocer antes de operar, y justo el que no se puede leer en un ticker.

## Instalación

El servidor habla el Model Context Protocol por stdio, así que funciona junto a cualquier cliente MCP.

```bash
pip install mcp-simple-vwap-slippage
```

O desde un clon:

```bash
git clone https://github.com/tordagaz-ops/simple-vwap-slippage
cd simple-vwap-slippage
python -m venv .venv
.venv/Scripts/activate      # Windows
pip install -e ".[dev]"
```

Requiere Python 3.10 o superior. Dos dependencias: `mcp` y `httpx`.

## Conectarlo a un cliente

Sirve cualquier cliente capaz de arrancar un servidor por stdio. El script de consola y el punto de entrada del módulo son equivalentes: usa el que prefieras.

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "vwap-slippage": {
      "command": "python",
      "args": ["-m", "mcp_vwap_slippage"],
      "env": { "MCP_LOCALE": "es" }
    }
  }
}
```

**Cursor, VS Code, Windsurf** y el resto aceptan el mismo trío `command` / `args` / `env` en su propio fichero de configuración. Si instalaste con `pip`, también funciona `simple-vwap-slippage` como `command` sin argumentos.

¿Prefieres un endpoint alojado? Ejecútalo por HTTP (ver [Autoalojamiento](#autoalojamiento)).

## Las herramientas

Las cinco son de solo lectura (`readOnlyHint: true`) y acceden a internet (`openWorldHint: true`). Los tamaños van en monedas base y los precios en la moneda cotizada, salvo que se indique otra cosa.

### `get_order_book`

El libro actual de un par: mejor compra y mejor venta, diferencial, ambas escaleras y el volumen total en reposo por lado.

| Argumento | Tipo | Por defecto | |
| --- | --- | --- | --- |
| `symbol` | string | — | Par en notación de Bybit, `BTCUSDT`, `ETHUSDC`. El caso no importa. |
| `depth` | int | `20` | Niveles por lado, 1–1000. Bybit solo sirve 1, 5, 25, 50, 100, 200, 500 y 1000, así que el valor se redondea hacia arriba al más cercano. |

```json
{
  "symbol": "BTCUSDT",
  "base_coin": "BTC",
  "quote_coin": "USDT",
  "tick_size": "0.1",
  "timestamp": "2026-11-26T09:26:15Z",
  "best_bid": 60785.6,
  "best_ask": 60785.7,
  "mid": 60785.65,
  "spread": 0.1,
  "spread_bps": 0.0165,
  "levels": { "requested": 5, "bids": 5, "asks": 5 },
  "bids": [{ "price": 60785.6, "size": 0.381057, "notional": 23162.7783792 }, "…"],
  "asks": [{ "price": 60785.7, "size": 0.993751, "notional": 60405.8501607 }, "…"],
  "depth": {
    "bids": { "levels": 5, "base": 1.27824, "quote": 77696.7122514 },
    "asks": { "levels": 5, "base": 1.032233, "quote": 62745.0208669 },
    "imbalance": 0.55323094
  }
}
```

`imbalance` es la proporción del valor cotizado en reposo que está del lado de la compra. Por encima de 0,5 significa que hay compradores en cola y que quien vende encuentra la ejecución más fácil.

### `quote_market_order`

Valora una orden a mercado y dice cuánto cuesta.

| Argumento | Tipo | Por defecto | |
| --- | --- | --- | --- |
| `symbol` | string | — | Par en notación de Bybit. |
| `side` | string | — | `buy` consume las ventas, `sell` consume las compras. |
| `amount` | number | — | Tamaño: en USDT para una compra y en monedas para una venta, por defecto. |
| `amount_unit` | string | según el lado | `quote` (USDT) o `base` (monedas). Anula el valor por defecto anterior. |
| `max_levels` | int | `200` | Hasta qué profundidad recorrer, 1–1000. Súbelo para órdenes muy grandes. |

```json
{
  "symbol": "BTCUSDT",
  "side": "buy",
  "amount": 250000.0,
  "amount_unit": "quote",
  "filled": 250000.0,
  "complete": true,
  "base_qty": 4.1126067434,
  "quote_qty": 250000.0,
  "vwap": 60788.6957338199,
  "reference_price": 60785.7,
  "reference": "best_ask",
  "slippage": 4.928e-05,
  "slippage_percent": 0.004928,
  "slippage_bps": 0.4928,
  "levels_consumed": 20,
  "worst_price": 60791.9,
  "suggested_limit_price": 60791.9,
  "message": null,
  "book": { "best_bid": 60785.6, "best_ask": 60785.7, "spread_bps": 0.0165, "levels": { "bids": 200, "asks": 200 } }
}
```

Dos detalles que importan:

- **El deslizamiento se mide contra el mejor precio**, no contra el punto medio. Una compra se compara con el mejor precio de venta y una venta con el mejor de compra, y el signo siempre es positivo cuando la ejecución es peor, de modo que el mismo número significa «coste» en ambos lados. Por eso una orden que cabe en el primer nivel tiene deslizamiento cero *por definición*: aun así paga medio diferencial. El campo `book.mid` está incluido para que puedas medir contra el punto medio tú mismo: `(vwap - mid) / mid`.
- **`suggested_limit_price`** es el peor precio que la orden alcanza realmente, redondeado al tick del par: hacia arriba en una compra y hacia abajo en una venta, para que el número siga siendo ejecutable en lugar de quedar justo dentro del mejor precio. Solo aparece con una ejecución completa: una parcial necesita más profundidad, no otro precio.

Si el libro no absorbe la orden entera, `complete` es `false`, `filled` es lo absorbible y `message` lo explica en el idioma activo. Eso es un resultado, no un error.

### `get_slippage_curve`

La misma orden con entre 2 y 12 tamaños, **todos valorados sobre una única instantánea**.

| Argumento | Tipo | Por defecto | |
| --- | --- | --- | --- |
| `symbol` | string | — | Par en notación de Bybit. |
| `side` | string | — | `buy` o `sell`. |
| `amounts` | number[] | — | De 2 a 12 tamaños en la misma unidad. |
| `amount_unit` | string | según el lado | `quote` o `base`. |
| `max_levels` | int | `200` | Profundidad a recorrer. |

La instantánea única es el objetivo. Dos llamadas separadas a `quote_market_order` traen dos libros distintos con un segundo de diferencia, y la tabla resultante no es comparable: la orden pequeña y la grande pueden valorarse contra mercados diferentes y la curva deja de ser monótona. Aquí, `points[i]` y `points[j]` comparten garantizadamente `reference_price`, `book.timestamp` y todos los niveles intermedios.

```json
{
  "symbol": "BTCUSDT",
  "side": "buy",
  "amount_unit": "quote",
  "reference_price": 60785.7,
  "spread_bps": 0.0165,
  "complete_points": 3,
  "points": [
    { "amount": 1000.0, "vwap": 60785.7, "slippage_bps": 0.0, "levels_consumed": 1, "complete": true },
    { "amount": 100000.0, "vwap": 60786.5487082021, "slippage_bps": 0.1396, "levels_consumed": 7, "complete": true },
    { "amount": 1000000.0, "vwap": 60798.0185364213, "slippage_bps": 2.0266, "levels_consumed": 61, "complete": true }
  ]
}
```

### `check_order_constraints`

Antes de enviar una orden a cualquier sitio, compruébala contra las reglas que Bybit publica para ese par.

| Argumento | Tipo | Por defecto | |
| --- | --- | --- | --- |
| `symbol` | string | — | Par en notación de Bybit. |
| `quantity` | number | — | Tamaño en monedas base. |
| `price` | number | `null` | Precio límite opcional, comprobado contra el tick. |

```json
{
  "symbol": "BTCUSDT",
  "status": "Trading",
  "trading": true,
  "quantity": 1e-07,
  "price": 60785.7,
  "notional": 0.00607857,
  "valid": false,
  "issues": [
    {
      "code": "min_quantity",
      "value": 1e-07,
      "minimum": 1e-06,
      "message": "La cantidad 0.0000001 está por debajo del tamaño mínimo de 0.000001."
    },
    {
      "code": "quantity_precision",
      "value": 1e-07,
      "decimals": 6,
      "message": "La cantidad 0.0000001 tiene más decimales de los 6 que admite el par."
    }
  ],
  "rules": {
    "min_order_qty": 1e-06,
    "max_order_qty": 230.0,
    "min_order_amt": 5.0,
    "max_order_amt": 8000000.0,
    "tick_size": "0.1",
    "quantity_step": "0.000001",
    "price_decimals": 1,
    "quantity_decimals": 6
  }
}
```

Cada problema trae a la vez un código para la máquina y los números que lo explican, así que un modelo puede corregir la orden en lugar de adivinar. `rules` aparece siempre, sea válida o no, de modo que la misma llamada también responde «¿cuál *es* el mínimo?».

Las reglas se guardan como cadenas a propósito: `tick_size` es `"0.1"` y `quantity_step` es `"0.000001"`, y una conversión a coma flotante los convertiría en `1e-06` y destruiría justo lo que indica cuántos decimales puedes enviar.

Esto valida las reglas del exchange; no juzga si el precio es razonable. Un precio límite de 95 000 sobre un mercado de 60 785 pasa todas las reglas de BTC/USDT.

### `search_symbols`

¿No sabes si un par existe o contra qué moneda cotiza? Busca por símbolo, moneda base o moneda cotizada.

| Argumento | Tipo | Por defecto | |
| --- | --- | --- | --- |
| `query` | string | `""` | Texto a buscar, por ejemplo `PEPE`. Vacío lista los pares más líquidos. |
| `quote_coin` | string | `null` | Filtro por moneda cotizada, por ejemplo `USDC`. |
| `limit` | int | `20` | Resultados a devolver, 1–100. |

```json
{
  "query": "ETH",
  "scanned": 499,
  "matches": 16,
  "returned": 3,
  "ranked_by": "24h turnover",
  "symbols": [
    {
      "symbol": "ETHUSDT", "base_coin": "ETH", "quote_coin": "USDT",
      "tick_size": "0.01", "min_order_qty": 1e-05, "min_order_amt": 5.0,
      "last_price": 1699.17, "change_24h": 0.0337, "change_24h_percent": 3.37,
      "turnover_24h": 274748958.1081299
    }
  ]
}
```

El orden es símbolo exacto primero, luego moneda base, luego prefijo y luego subcadena; los empates se resuelven por volumen de 24 horas, que viene de una petición adicional que cubre todo el mercado. Si esa petición falla, la búsqueda sigue funcionando e indica `"ranked_by": "symbol name"`.

Una misma moneda suele tener varios pares —`ETHUSDT`, `ETHUSDC`, `ETHEUR`, `ETHBTC`— y no todos tienen la misma profundidad. Elegir el de más volumen suele ser la operación más barata, y por eso está ese campo.

## Cómo funciona la aritmética

Una valoración VWAP es un recorrido por la escalera, no una fórmula:

1. Toma los niveles del lado que consumes: ventas para una compra, compras para una venta.
2. En cada nivel toma el menor entre lo que queda por ejecutar y lo que el nivel absorbe.
3. Detente cuando la orden esté completa o el libro se acabe.
4. `vwap = cotizado gastado / base recibida`.

El modelo no redondea a propósito: ni precio de referencia, ni ajuste al tick, ni modelo de comisiones. El único número derivado después es `suggested_limit_price`, y existe porque una orden límite lo necesita.

Las comisiones **no** están incluidas. La comisión de taker de Bybit es adicional y depende de tu nivel; añádela tú si comparas contra una estrategia maker.

## Configuración

| Variable | Por defecto | |
| --- | --- | --- |
| `MCP_LOCALE` | `en` | Títulos, descripciones, documentación de parámetros y mensajes de error: `en`, `es`, `ru`. Si falta, usa `LANGUAGE`, luego `LANG` y por último inglés. |
| `MCP_TRANSPORT` | `stdio` | `stdio`, o `http` para un endpoint HTTP con streaming. |
| `MCP_HOST` | `0.0.0.0` | Dirección de escucha para el transporte HTTP. |
| `MCP_PORT` | `8000` | Puerto para el transporte HTTP. |

Los datos de mercado se cachean brevemente para que una ráfaga de llamadas idénticas cueste una sola petición: los libros 1,5 segundos, la lista de instrumentos una hora y la tabla de volumen de 24 horas un minuto. Por tanto las valoraciones tienen como máximo 1,5 segundos de antigüedad, algo que se declara en `book.timestamp` en cada respuesta.

## Autoalojamiento

```bash
# stdio, lo predeterminado
python -m mcp_vwap_slippage

# HTTP con streaming en :8000
MCP_TRANSPORT=http MCP_PORT=8000 python -m mcp_vwap_slippage
```

Docker, si prefieres una imagen sellada:

```bash
docker build -t simple-vwap-slippage .
docker run -i --rm simple-vwap-slippage                          # stdio
docker run -p 8000:8000 -e MCP_TRANSPORT=http simple-vwap-slippage
```

Se incluye `smithery.yaml`, así que el repositorio también puede desplegarse como servidor alojado en Smithery desde el runtime de Python sin imagen alguna.

## Desarrollo

```bash
pip install -e ".[dev]"
pytest                      # todo lo que la red permite
pytest -m "not live"        # solo sin conexión: 197 pruebas
pytest -m live              # 31 pruebas contra la API real de Bybit
pytest -m e2e               # arranca el servidor y le habla por JSON-RPC
```

Cuatro capas, cada una cubriendo lo que la anterior no puede:

- **Unidad** — los analizadores y el recorrido VWAP, contra cargas que reproducen el formato exacto de Bybit (precios y tamaños como cadenas, errores como `HTTP 200` con un `retCode` distinto de cero).
- **Nivel de herramienta** — las mismas pruebas otra vez a través de una sesión MCP real en memoria, así se cubren los esquemas generados, las anotaciones y el envoltorio del contenido estructurado.
- **En vivo** — la API real, omitida en lugar de fallida cuando no hay conexión.
- **Extremo a extremo** — `python -m mcp_vwap_slippage` en un subproceso, JSON-RPC en crudo por stdio. Sin importaciones, así que un fallo de empaquetado o un `print` suelto en stdout falla aquí.

## Limitaciones

- **Una instantánea, no una promesa.** El libro se mueve entre la valoración y la ejecución. El deslizamiento se mide sobre liquidez en reposo e ignora órdenes ocultas, icebergs y latencia.
- **Solo spot.** Los perpetuos de Bybit se valoran de otra forma y llevan financiación; aquí no se usa `category=linear`.
- **Un solo mercado.** Sin comparación entre exchanges ni enrutamiento.
- **Sin comisiones**, sin coste de préstamo, sin seguimiento fiscal.

## Origen de los datos

Datos públicos de mercado de la [API V5 de Bybit](https://bybit-exchange.github.io/docs/v5/intro). Este proyecto no está afiliado ni respaldado por Bybit.

## Gratis, y se agradecen las donaciones

Este servidor es gratuito: todas las herramientas se pueden llamar sin pago, sin
registro y sin clave de API. Si te ahorra tiempo o dinero, puedes enviar una
donación -- llega directamente al desarrollador, sin plataforma de por medio.

| Red | Activo | Dirección |
| --- | --- | --- |
| Base | USDC / ETH | `0x832e9e0FC60c35A07cf80846A9eD27aa7cb4F637` |
| Ethereum | ETH | `0x832e9e0FC60c35A07cf80846A9eD27aa7cb4F637` |

Nada en el código depende de las donaciones: sin telemetría, sin comprobación de
licencia, sin demo que caduque. Todo el código está bajo licencia MIT.

## Relacionado

El mismo mercado, con más alcance: **[FundingScope](https://fundingscope.45.15.176.8.nip.io/tools)** es un servidor MCP alojado para
la otra mitad de la imagen — diferenciales de financiación entre exchanges ordenados por
rentabilidad anualizada, base del perpetuo frente al spot, interés abierto, deslizamiento VWAP
sobre el libro real para un nocional dado, seguridad de tokens y tasas del Banco de Rusia, todo
en un solo endpoint con clave de prueba gratuita. Este servidor sigue siendo gratuito,
autónomo y sin clave; aquel es para cuando una sola llamada debe responder la pregunta completa.

## Licencia

MIT — ver [LICENSE](LICENSE).
