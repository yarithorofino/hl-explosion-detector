Detector apagado el 13 nov 2026 por decisión del propietario; el repo se conserva como base para un futuro servidor.

El paper (trend4h, squeeze4h, trapped_shorts1h y c1_maker) es otro programa en el mismo repo. No compra ni vende. El horario está en `.github/workflows/trend4h.yml`.

El piloto seg_v1 sí puede mandar órdenes, pero nace en ensayo. El horario está en `.github/workflows/seg_live.yml`. Cómo encenderlo está más abajo, en **Piloto en vivo seg_v1**.

# Detector de explosiones (Hyperliquid)

Este programa mira los perpetuos de Hyperliquid (el mercado principal y los de HIP-3, nunca el spot) y avisa cuando tres cosas técnicas se cumplen a la vez en una hora. No compra ni vende. Solo avisa.

GitHub lo ejecuta cada 15 minutos. El horario y las pasadas de cada arranque no han cambiado.

Lo único que llama al webhook, y por tanto despierta el análisis de pago, es un **corto** `confluence_1h`. Un largo que cumple las tres cosas se anota y no se envía.

## Qué se mira

En cada pasada entran **todos** los perpetuos con volumen de 24 horas de al menos **5 millones de dólares**. En un mercado HIP-3, además, el interés abierto tiene que ser de al menos **1 millón**. El spot no se pide.

La hora no espera a que el reloj la cierre. Se arma con las **últimas 4 velas de 15 minutos ya cerradas** (una hora entera de precio y de volumen) y se compara con las velas de 1 hora ya cerradas que terminan antes de que empiece esa ventana. A en punto, esa hora corrida es la hora que acaba de cerrar. A y cuarto, y media y menos cuarto, la ruptura se ve en ese cuarto de hora. El volumen no se prorratea: un trozo de hora multiplicado por cuatro convertiría un pico de 15 minutos en un falso clímax.

Hace falta las tres cosas, en largo:

1. **Tendencia.** El cierre de esa hora está por encima de la EMA20 de 1h, y la EMA20 está por encima de la EMA50.
2. **Ruptura.** Ese cierre está por encima del máximo de las 20 velas de 1h cerradas anteriores (canal de Donchian).
3. **Volumen con presión agresiva.** El nocional de esa hora es al menos **1,5 veces** la media de esas 20 horas, y en esa hora el agresor compró más de lo que vendió (delta: compras menos ventas).

El corto es el espejo (cierre por debajo de la EMA20, EMA20 por debajo de la EMA50, cierre por debajo del mínimo de 20, el mismo volumen y más venta agresiva que compra) y, además, el funding tiene que estar **por encima de −0,01%/h**. Si el funding no viene o es igual o más negativo, el corto no sale. El largo no mira el funding. El largo se escribe en el CSV con estado `shadow_long` y **no se envía**: no gasta uno de los 8 despertares ni abre la pausa de 4 horas de esa moneda. La misma fila no se repite hasta pasadas 4 horas.

El delta no viene en las velas. `recentTrades` solo devuelve los últimos intercambios de unos segundos, así que no se usa como si fuera la hora. Cada ejecución escucha la cinta pública (`trades` por websocket; el lado B es compra agresiva y el lado A es venta). La cobertura de una moneda **empieza cuando el servidor confirma la suscripción**, no cuando se envía: si no hay confirmación, esa hora no cuenta como vista. Si la cinta ha visto al menos el **95%** de la hora, con un hueco de como mucho **3 minutos**, el delta es el de esa cinta (`delta_source: "tape"`). En GitHub el trabajo dura una hora y luego se apaga, y el siguiente a menudo arranca minutos después: esa hora no llega al 95%. Entonces no se inventa un delta en dólares. La presión se mira en el cierre de la propia hora (el close location de Williams: +1 es el máximo, −1 el mínimo). Un largo pide un cierre en la mitad alta, un corto en la mitad baja. El aviso lo dice con `delta_source: "close_location"` y `delta` a null. Un cierre justo en el medio, o una vela sin rango, no pasa.

Tampoco se avisa si el precio de ahora ya está a más de **2 ATR** de 1 hora más allá del nivel de ruptura. Dos es el mismo múltiplo que el stop mínimo: más lejos que eso, la entrada llega tarde. Como un aviso válido está como mucho a 2 ATR del nivel, el stop de 2 ATR queda en el nivel o por debajo. Si el último giro queda más lejos, el stop se abre hasta ese giro.

Cada moneda espera **4 horas** después de un POST. Hay como máximo **8 despertares al día**: cada POST es un despertar, aunque lleve varias monedas. Un largo no cuenta. De **00:00 a 08:00** (Madrid) no hay POST. Un corto se anota `quiet` y, si a las 8 la hora sigue siendo válida, puede salir entonces. La pausa de 4 horas no se gasta de noche ni con un largo.

El aviso lleva la moneda, el dex, el lado (`short`), las tres confluencias (EMA20, EMA50, nivel Donchian, múltiplo de volumen y delta), la marca, el volumen de 24 horas, el interés abierto, el funding, la prima, el ATR, una entrada (la marca de ahora) y el stop. El stop no ha cambiado: como mínimo 2 ATR, y más lejos si el nivel de ruptura o el último giro quedan más allá. El objetivo que manda es **TP1 a 2R**: dos veces la distancia de la entrada al stop, hacia el lado del corto. TP2 queda a 3R. En el webhook y en el CSV, `tp1` es ese 2R, `rr` es 2, `tp2` es el 3R, `rr_tp2` es 3 y `tp_kind` es `2r`. El largo, que solo se anota, sigue llevando el objetivo estructural de antes (`estructural`, `mixto` o `medido`).

La fase 1 antigua (el salto de 1 hora, el de 15 minutos y la escalera) puede seguir saliendo en la tabla del ciclo, pero **no llama al webhook**. Las señales tempranas (absorción, volumen relativo, compresión, interés abierto, delta de absorción y funding) están apagadas: no se calculan y no hay repaso de sombra del 24 nov. Las preparaciones (`setup_scanner`) y el aviso `entry_ready` también están apagados.

El recuento está en `data/confluence/` de la rama `detector-state`: una fila por corto enviado, largo anotado (`shadow_long`), silencio, sin delta, extendido o parado por el cupo. Se guardan 21 días.

El estudio de velas de 1h de los últimos 14 días (sin delta, y solo en los 30 perps líquidos con más volumen, para caber en el cupo de la API) está en `reports/confluence_replay_2026-11-11.md`. El directo mira todos los que pasan el filtro, no solo esos 30.

## Qué tienes que hacer tú

1. En este pull request, pulsa **Merge** para juntarlo con `main`. Hasta que no esté en `main`, el horario no arranca.
2. Crea los dos secretos de abajo. Sin ellos el detector sigue mirando, pero no envía nada (en el registro pone `dry-run`). Un dry-run de una confluencia de verdad cuenta como despertar del día, para no repetir el mismo aviso cada cuarto de hora.
3. Permite que Actions escriba en el repositorio. Abajo está el sitio exacto.
4. Lanza la prueba manual del webhook.
5. Cuando esa prueba salga bien, **para la copia del ordenador**. Si las dos siguen activas, el aviso puede llegar dos veces.

### Los dos secretos

```
EXPLOSION_WEBHOOK_URL
EXPLOSION_WEBHOOK_AUTH
```

Dónde crearlos: este repositorio → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**.

- **EXPLOSION_WEBHOOK_URL**: solo la dirección, la que empieza por `https://`.
- **EXPLOSION_WEBHOOK_AUTH**: la línea entera de la cabecera, por ejemplo `Authorization: Bearer xxxxx`.

Sin comillas. El programa no escribe la dirección ni el token en el registro. No los pongas en este README, en el código, ni en una issue: el repositorio es público.

### Permiso para guardar la memoria

1. **Settings** → **Actions** → **General**.
2. En **Workflow permissions**, elige **Read and write permissions**.
3. Pulsa **Save**.

Sin esto, el paso **Guardar estado** falla con un 403 y cada ejecución empieza de cero.

### Probar el webhook a mano

1. **Actions** → **Detector de explosiones** → **Run workflow**.
2. Rama **main**. Marca **Enviar un POST de prueba al webhook**.
3. En el job **detectar**, paso **Pasadas del detector**:
   - `force_test status=posted` → el webhook ha respondido.
   - `force_test status=dry_run` → faltan los secretos.
   - `force_test status=post_failed` con HTTP 401 o 403 → la cabecera no es la que espera el webhook.

La prueba no gasta el cupo ni la pausa, y se puede lanzar de madrugada. Manda un solo objeto de prueba:

```json
[
  {
    "test": true,
    "source": "hl-explosion-detector",
    "message": "POST de prueba manual",
    "detected_at_madrid": "2026-06-15 14:15"
  }
]
```

Un aviso de verdad es una lista. Si en el mismo cuarto de hora saltan varias monedas, van todas en ese único POST. `funding_pct` y `premium_pct` van en porcentaje por hora. `delta` es el nocional comprado menos el vendido en esa hora. `delta_coverage` es la fracción de la hora que la cinta llegó a ver.

```json
[
  {
    "type": "confluence_1h",
    "coin": "BTC",
    "dex": "main",
    "side": "short",
    "side_label": "corto",
    "ema20": 98420.5,
    "ema50": 97110.2,
    "donchian": 99150.0,
    "vol_mult": 1.8,
    "delta": -12500000.0,
    "delta_source": "tape",
    "close_location": -0.64,
    "buy_ntl": 35500000.0,
    "sell_ntl": 48000000.0,
    "delta_coverage": 0.98,
    "mark": 99540.0,
    "dayNtlVlm": 2500000000.0,
    "oi_usd": 1800000000.0,
    "funding_pct": 0.00125,
    "premium_pct": -0.0364,
    "atr": 420.0,
    "entry": 99540.0,
    "sl": 100380.0,
    "sl_kind": "2atr",
    "tp1": 97860.0,
    "tp2": 97020.0,
    "rr": 2.0,
    "rr_tp2": 3.0,
    "tp_kind": "2r",
    "extension_atr": 0.93,
    "detected_at_madrid": "2026-06-15 14:15"
  }
]
```

## Cómo leer una ejecución

En **Actions** → **Detector de explosiones** → job **detectar** → **Pasadas del detector**.

La primera tabla es la fase 1, que ya no despierta nada. Debajo está la de la confluencia, que sí puede hacer POST.

| Estado | Qué ha pasado |
| --- | --- |
| `posted` | Se envió el webhook. Solo cortos. |
| `dry_run` | Había un corto, pero faltan los secretos. Cuenta como despertar y deja la pausa de 4 horas. |
| `shadow_long` | Largo con las tres confluencias. Anotado, sin POST. No gasta el cupo ni la pausa. |
| `quiet` | Corto de noche. Anotado, sin POST. No gasta la pausa. |
| `tope` | Ya van 8 despertares hoy. |
| `post_failed` | El POST falló. No gasta cupo ni pausa. |
| `sin_delta` | Precio y volumen sí, pero la cinta no cubre la hora. No se envía. |
| `sin_presion` | Hay delta, pero no empuja el lado de la ruptura. No se envía. |
| `extendido` | El precio ya está a más de 2 ATR del nivel. |
| `veto_funding` | El corto no pasa el funding. |

```
confluencia universo=78 velas=140 filas=1 enviados=1 status=posted
```

`enviados` es el número de monedas del POST. El cupo suma 1 por POST. La fase 1, cuando anota, puede decir `watch_only`: eso no es un envío.

## Dónde se guarda la memoria

En la rama **`detector-state`**, reescrita en cada pasada. No lleva secretos.

- `data/detector_state.json` — pausas, cupo y la cinta agregada
- `signals/explosion_alerts.jsonl` — historial corto
- `data/scans/` — tabla de la fase 1 (14 días)
- `data/confluence/AAAA-MM-DD.csv` — filas de confluencia (21 días)
- `LEEME.txt`

`data/shadow/` ya no se escribe. Si un ciclo no lee Hyperliquid, no toca esa memoria.

## Horario

El cron es `*/15 * * * *` (UTC). En este repositorio público GitHub a menudo arranca el horario solo una vez por hora, así que cada arranque hace **5 pasadas**: al empezar, y luego en el :00, :15, :30 y :45 más 20 segundos, sin pasar de unos 60 minutos. El tope del job es 70 minutos.

Durante el trabajo, un proceso aparte escucha la cinta. Cada pasada la guarda. Si la escucha se cae, el ciclo sigue y esas horas quedan en `sin_delta`.

Después de cada pasada se guarda la rama `detector-state`. Si llega otro trabajo, espera; el que corre, al terminar una pasada, le deja el sitio.

En un repositorio público GitHub apaga los horarios tras 60 días sin actividad. Guardar estado es un commit, así que mientras el detector funcione no deberían cumplirse. El horario solo corre con el fichero en `main`.

## Si algo falla

- `dry-run` → revisa los dos secretos.
- HTTP 401 o 403 → vuelve a pegar `EXPLOSION_WEBHOOK_AUTH`, la línea completa.
- **Guardar estado** con 403 → falta **Read and write permissions**.
- No hay ejecuciones → el pull request no está en `main`, o el horario se apagó.
- Muchas filas `sin_delta` al principio → la cinta todavía no ha cubierto una hora. No se envían.

## Paper: tendencia, squeeze, trapped shorts y c1

Cuatro libros de papel, separados. trend4h, squeeze4h y trapped_shorts1h arriesgan el **0,25%** de **10.000 USDC** de papel por operación (25 USDC hasta el stop inicial). La comisión de esos tres es **0,07%** por lado. c1_maker arriesga el **0,25%** de **1.000 USDC** (2,50 USDC) y usa las comisiones de abajo. El funding horario se suma aproximadamente en los tres primeros, sobre el nocional de la entrada: si el funding es positivo, el largo lo paga y el corto lo cobra. El R de esos tres es el resultado neto dividido por esos 25 USDC. c1_maker no suma funding: su R sale solo del precio y de las comisiones maker y taker. No hay claves de exchange y no se envía ninguna orden. La API que se usa es la info pública.

Los cuatro comparten el workflow **Paper 4h** (`cron: 2 * * * *`, a las :02 UTC) y la rama `detector-state`. Cada hora se añade una fila por perp a `data/market_log/AAAA-MM-DD.csv` (moneda, mark, OI en contratos, OI en dólares, funding, premium, volumen de 24h, dex). Se guardan 120 días. Esas columnas no cambian: trapped_shorts1h sigue leyendo el OI en contratos de ese fichero. La lógica de 4h solo corre cuando hay una vela de 4h recién cerrada (cierra a las 0, 4, 8, 12, 16 y 20 UTC). Si el job llega tarde, procesa la vela que ya esté cerrada; no se la salta por no ser exactamente las :02.

### Registro para investigación

Después de los libros, la misma pasada escribe tres registros más. Si uno falla, el fallo queda en el log y los libros no se tocan. No hay claves: solo `https://api.hyperliquid.xyz/info` y el websocket público de trades.

**Libro.** `data/orderbook_log/AAAA-MM-DD.csv`, una fila por perp y hora. Entran los 120 perps con más volumen de 24 horas y, además, cualquier perp del dex principal o de un HIP-3 con más de 1 millón de dólares. El 16 nov 2026 el universo listado era de unos 350 nombres y el corte dejaba 137. `l2Book` devuelve como mucho 20 niveles por lado. En BTC, el libro sin agregar no llega al 0,05% del mid, así que el spread en puntos básicos sale del libro a precisión completa y la profundidad sale del agregado más fino que todavía distingue esa banda y la cubre (`nSigFigs` 3 en BTC; 4 y 3, o 3 y 2, cuando el precio cae en un cubo más ancho). La profundidad es nocional (precio por tamaño) de bid y de ask dentro del 0,5%, del 1% y del 2% del mid. El desequilibrio es `(bid − ask) / (bid + ask)`. `complete_*` vale 1 cuando esos niveles llegan hasta el borde de la banda; si vale 0, la cifra es un mínimo porque el libro se cortó antes. Una banda más estrecha que el cubo se deja vacía. El precio de un nivel agregado es el del cubo, así que el borde puede quedar a un cubo de distancia. `sig_*` dice qué agregado se usó (`full` es el libro sin agregar). Se guardan 120 días.

**Listados.** Cada hora se compara el universo (dex principal y HIP-3, con el apalancamiento máximo) con `data/listings_snapshot.json`. La primera hora solo guarda la foto: no anota como alta todo lo que ya cotiza. Desde la siguiente, `data/listings_log.csv` añade una fila con la hora UTC en que se ve el cambio (`listing`, `delisting` o `max_leverage`). Si un dex no responde, sus monedas se copian de la foto anterior y no se dan de baja. Si `perpDexs` falla, los HIP-3 que no se han podido pedir se conservan igual.

**Liquidaciones.** Hyperliquid no tiene un feed público de liquidaciones de todo el mercado, usable desde un job horario.

- El websocket `trades` y `recentTrades` devuelven `coin`, `side`, `px`, `sz`, `hash`, `time`, `tid` y `users`. No hay marca de liquidación. Está así en el tipo `WsTrade` de la documentación y en un print real de `recentTrades` de BTC del 16 nov 2026.
- El campo `liquidation` (`liquidatedUser`, `markPx`, `method`) existe en los fills de una cartera (`userFills`, `userFillsByTime`) y en `userEvents`. Eso es por dirección, con un tope de usuarios en el websocket, y no cubre el mercado sin una lista de carteras. Este programa no la pide.

Lo que se guarda, y cómo leerlo:

- `data/liq_trades_log/AAAA-MM-DD.csv` es una liquidación real solo en este sentido: un trade del websocket público cuyo payload trae el campo `liquidation`. Hoy ese fichero sale vacío. Si el campo apareciera, cada fila sería un print visto durante la muestra, no el total de la hora. No se guardan las direcciones de `users`.
- `data/liq_tape_log/AAAA-MM-DD.csv` es la prueba de que la muestra corrió: una fila por hora con los segundos, las monedas, los trades vistos y cuántos traían marca. Son 3 minutos sobre las 40 monedas de más volumen, en paralelo con el resto de lecturas. Una muestra sin marcas no dice que no hubiera liquidaciones: dice que el print público no las señala.
- `data/liq_proxy_log/AAAA-MM-DD.csv` es un proxy, no una liquidación. `proxy` vale 1 cuando coinciden tres cosas: el OI en contratos cae al menos un 2% frente a la fila anterior de `market_log` (exactamente una hora antes; si falta esa fila, el hueco queda en `oi_gap_h` y `proxy` queda en 0), el rango de la vela de 1h recién cerrada, `(máximo − mínimo) / apertura`, es al menos un 1%, y el nocional de esa vela es al menos el doble de la media de las 24 horas cerradas anteriores (hacen falta al menos 12). Un cierre voluntario, un vencimiento o un hueco de la foto pueden dar el mismo dibujo. `oi_drop_pct`, `range_pct` y `vol_mult` van sueltas para poder repetir el cálculo con otros umbrales. No se rellena el pasado.

Para estudiarlos hace falta pandas. Los CSV viven en `detector-state`, no en `main`:

```
git fetch origin detector-state
git checkout origin/detector-state -- data/market_log data/orderbook_log data/liq_proxy_log data/liq_trades_log data/liq_tape_log data/listings_log.csv data/listings_snapshot.json
```

```python
import research_logs
books = research_logs.load_orderbook_log("data")
proxy = research_logs.load_liq_proxy_log("data")
```

Con el universo del 16 nov 2026 (137 nombres), el libro son unos 1–2 minutos (dos o tres `l2Book` por nombre, peso 2) y las velas del proxy unos 4–6 minutos (peso 20 más el extra por velas, con el cupo de 800/min que ya usa el cliente). La cinta de 3 minutos corre a la vez, así que no se suma entera. En total unos 6–12 minutos encima del paper, dentro del tope de 40 del workflow. Una fila realista del libro ocupa unos 200 bytes y una del proxy unos 150: cerca de 1,5 MB al día y unos 180 MB a los 120 días, además del `market_log`. La cinta y los listados no mueven esa cifra.

Un disparo manual con **test** manda, además, un solo POST `test: true` y `paper: true`. Ese objeto no abre ni cierra una posición. La pasada sigue haciendo el paper normal.

### trend4h

**Reactivado el 2026-12-30, solo en papel.** Ya no figura en `PAUSED_BOOKS` de `paper_run.py`. Vuelve a abrir posiciones nuevas y a enviar avisos de entrada. El historial de `data/trend4h/` se conserva. El resumen semanal no marca este libro como pausado. Sigue sin enviar órdenes reales.

Universo fijo del dex principal: AAVE, ADA, ASTER, AVAX, BNB, BTC, CRV, DOGE, ENA, ETH, FARTCOIN, HYPE, LAUNCHCOIN, LINK, LIT, MKR, PAXG, PUMP, SOL, SUI, TAO, XPL, XRP, ZEC, kPEPE. Si una moneda no está en `metaAndAssetCtxs` o está delistada, se anota en el registro y se salta.

En velas de 4h ya cerradas: EMA100 y EMA200 del cierre (hacen falta al menos 600 velas) y ATR(14) de Wilder. Si la EMA100 cruza por encima de la EMA200, largo; si cruza por debajo, corto. La entrada de papel es la apertura de la vela de 4h siguiente. Si esa apertura todavía no está en la respuesta, se usa la marca del momento. El stop inicial es la entrada menos (o más, en corto) 3 ATR de la vela de la señal. No hay take profit.

Se sale si el máximo o el mínimo de una vela de 4h toca el stop (si la vela abre ya al otro lado, el fill es la apertura), si hay un cruce contrario (la salida y la entrada opuesta son la apertura siguiente: se da la vuelta) o al cumplir 180 velas (30 días). Como máximo 10 posiciones, una por moneda. Lo que no cabe se anota `skipped_cap` y no se envía.

### squeeze4h

**Pausado desde 2026-12-29.** Figura en `PAUSED_BOOKS` de `paper_run.py`. No abre posiciones nuevas ni envía avisos de entrada. Las posiciones que ya estaban abiertas se siguen gestionando hasta su salida normal (stop, trailing o plazo); esas salidas sí se anotan y se avisan. El historial de `data/squeeze4h/` se conserva. El resumen semanal indica `paused: true` y `paused_since`. Para reactivar las entradas, quitar `squeeze4h` de `PAUSED_BOOKS`.

Solo largos. Universo: perps del dex principal con volumen de 24h de al menos 5 millones de dólares. HIP-3 no entra. Se mira cuando cierra una vela de 4h.

La anchura de Bollinger(20, 2) es `(banda alta − banda baja) / media`, con desviación poblacional. `bwpct` es el percentil de esa anchura en las últimas 180 velas de 4h (de 0 a 1). Hace falta que el mínimo de las tres velas anteriores a la de disparo sea 0,05 o menos. El disparo: el cierre supera el máximo de las 20 velas anteriores y el volumen (el de la vela, en moneda) es al menos 1,5 veces la media de esas 20.

La salida es común con trapped shorts. Stop inicial: entrada − 3 ATR(14). El trailing es el máximo desde la entrada menos 5 ATR(14) de la vela que se acaba de cerrar, y solo sube. A los 240 velas se sale en la apertura siguiente. Máximo 10 posiciones, una por moneda.

### trapped_shorts1h

Solo largos, mismo universo líquido de 5 millones, sin HIP-3. Cada hora, sobre la vela de 1h que acaba de cerrar.

El interés abierto sale solo de `data/market_log` (contratos, no dólares). Hasta que ese registro no cubre 7 días el libro no abre nada y el registro dice `warming_up`. No se rellena el pasado. Cuando ya hay historia: el OI de ahora es al menos un 20% mayor que el de hace 168 horas, el precio de las últimas 168 velas de 1h está entre −15% y +5%, y la prima actual es negativa. El disparo: la vela cerrada sube al menos un 3% de la apertura al cierre, con volumen de al menos 3 veces la media de las 20 velas anteriores.

Stop inicial: entrada − 2 ATR(14). Trailing: máximo desde la entrada menos 4 ATR, y solo sube. A las 120 velas se sale. Máximo 5 posiciones, una por moneda.

### c1_maker

**Pausado desde 2026-12-29.** La pasada compartida de `paper_run.py` no ejecuta este libro, según `PAUSED_BOOKS`. Sus ficheros `data/c1_maker/` se siguen restaurando y guardando sin cambios, y el resumen semanal conserva sus estadísticas e indica `paused: true` y `paused_since`. Para reactivarlo, quitar `c1_maker` de `PAUSED_BOOKS`; el motor recupera las velas disponibles del periodo pausado.

Solo cortos, en papel. Universo: todos los perpetuos del dex principal que devuelve `perps_all`. No hay filtro de liquidez y no entra HIP-3. Cada hora, sobre velas de 1h ya cerradas. El volumen de 24h y la profundidad del libro se guardan como referencia; no deciden la señal. El libro en directo es la variante **A**. B y C usan el mismo motor con otros parámetros y salen en el repaso.

Una vela señala solo si las 48 horas de cierres que terminan en ella, y las 24 horas de máximos que terminan en ella, van seguidas. Si falta una hora, esa ventana no cuenta.

- `up48 = cierre / mínimo de esos 48 cierres − 1 >= 0,40`
- `dd24 = cierre / máximo de esos 24 máximos − 1 <= −0,06` en A y B (al menos un 6% por debajo del máximo de 24h, sin tope superior). En C el umbral es **−0,03**.
- `ret1h = cierre / cierre de la hora anterior − 1 <= −0,03`

Si `up48 >= 1` (el cierre ha doblado el mínimo de esos 48 cierres), el aviso lleva `ta_extreme: true`. No cambia la orden. Una moneda no vuelve a señalar hasta pasadas **12** velas de su señal anterior, y tampoco mientras tenga un límite vivo o una posición abierta.

La orden de papel es una venta límite en el cierre más **0,25 ATR(14)**, viva las **3** velas siguientes. No se envía a ningún sitio. Se llena solo si el máximo de una de esas velas queda **por encima** de `límite × 1,0005` (tiene que atravesarlo; tocarlo no basta). El fill es el precio límite, comisión **maker 0,015%**, sin slippage.

1R es la distancia de la entrada al stop. El stop es taker y puede saltar en la vela del fill: se ejecuta en el stop, o en la apertura si la vela abre ya por encima, y ese precio se empeora un **0,01%** (el mismo slippage pequeño del estudio de confluencia). La comisión de esa salida es **0,045%**. El objetivo es una compra límite maker en `entrada − tp_r × 1R`. No puede llenarse en la vela de la entrada, y solo se llena si el mínimo atraviesa el objetivo (`mínimo < objetivo × 0,9995`), al precio del objetivo y con comisión maker 0,015%. Si una vela posterior toca el stop y el objetivo, sale el stop. El funding horario entra en el R con el mismo signo que en los otros libros: si es positivo, el corto lo cobra.

| Variante | dd24 | Stop | Objetivo | Máximo de velas |
| --- | --- | --- | --- | --- |
| A (directo) | ≤ −6% | 1,5 ATR | 1R | 12, al cierre |
| B | ≤ −6% | 2 ATR | 1R | 24, al cierre |
| C | ≤ −3% | 2 ATR | 1,5R | 36, al cierre |

La salida por tiempo es el cierre de esa última vela, empeorado el mismo 0,01%, con comisión taker. Una moneda a la vez, como máximo **10**. Cada una arriesga 2,50 USDC. Lo que no cabe se anota `skipped_cap` y no se avisa.

Si las tres velas no atraviesan el límite, la señal se anota `expired-unfilled`. El contrafactual entra a taker en la apertura siguiente (el mismo 0,01% en contra) y recorre el mismo stop, objetivo, plazo y funding. No ocupa una de las 10 plazas.

En cada pasada, los límites que siguen vivos leen el `l2Book` público: mejor ask, nocional ask a un precio igual o mejor que el límite, y si el límite queda dentro del spread (`inside`), por detrás del mejor ask (`beyond`) o cruzando el bid (`through`). Un fallo de una moneda no tira el libro. Si el libro entero falla, el fallo queda en el log y los otros tres no se tocan.

```
python3 c1_replay.py --days 120
```

### Avisos

Solo hay POST en una entrada, en una salida (con R) y en el resumen semanal. El webhook es el mismo de antes (`EXPLOSION_WEBHOOK_URL` y `EXPLOSION_WEBHOOK_AUTH`). Si faltan, la pasada sigue y anota `dry-run`. El cuerpo es una lista, como el detector. La dirección y el token no se escriben en el registro.

Una entrada lleva `type` `trend4h_entry`, `squeeze4h_entry` o `trapped_shorts1h_entry`, y `paper: true`, moneda, lado, entrada, stop, ATR, EMA100 y EMA200 (null si ese libro no las usa), la hora de la vela y la marca. Una salida es `*_exit` y añade el R y el motivo (`stop`, `reverse` o `time`). `skipped_cap` no se envía.

c1_maker avisa al dejar el límite (`c1_maker_order`), al fill (`c1_maker_fill`) y al salir (`c1_maker_exit`). La salida lleva `exit_reason` `tp`, `sl`, `time` o `expired-unfilled`. El cuerpo lleva `book: "c1_maker"`, `variant: "A"`, `paper: true`, la moneda, `side: "short"`, el límite, la entrada (null hasta el fill), `sl`, `tp`, el R cuando ya se conoce, `up48`, `dd24`, `ret1h` y `ta_extreme`. `skipped_cap` no se envía. En `expired-unfilled` el R es el del contrafactual taker si esa salida ya ha ocurrido dentro de las tres velas; si sigue abierto, el R queda en el CSV cuando cierra y el POST de la caducidad lleva `r` null.

El resumen semanal lleva `type` `trend4h_weekly`. Sale en la primera pasada a partir del lunes a las 08:00 UTC, una vez por semana ISO. Si esa hora no corre (el cron horario puede caer en 07:29 o en 09:21) o el POST no responde 2xx, se reintenta en la siguiente pasada. Un fallo de este POST no toca los libros. Arriba van las cifras de trend4h (posiciones abiertas, cierres, R acumulada, acierto). `books` repite eso para los cuatro libros, con el recuento de la última semana. En c1_maker ese recuento usa los cierres con fill (`status: closed`), funding incluido. Los límites sin fill están en el CSV. Mientras un libro esté en `PAUSED_BOOKS`, su bloque incluye `paused: true` y `paused_since`.

### Dónde queda el papel

En la rama **`detector-state`**, junto a la memoria del detector:

- `data/trend4h/open.json` y `data/trend4h/trades.csv`
- `data/squeeze4h/open.json` y `data/squeeze4h/trades.csv`
- `data/trapped_shorts1h/open.json` y `data/trapped_shorts1h/trades.csv`
- `data/c1_maker/open.json` y `data/c1_maker/trades.csv`
- `data/paper/runner.json` — semana ISO ya enviada (`last_weekly_sent`, por ejemplo `2026-W47`), solo tras un POST 2xx
- `data/market_log/AAAA-MM-DD.csv` — OI horario; las columnas no cambian
- `data/orderbook_log/AAAA-MM-DD.csv` — profundidad y spread
- `data/listings_log.csv` y `data/listings_snapshot.json` — altas, bajas y apalancamiento
- `data/liq_proxy_log/AAAA-MM-DD.csv` — proxy de OI, rango y volumen
- `data/liq_trades_log/AAAA-MM-DD.csv` — trades públicos con campo `liquidation`
- `data/liq_tape_log/AAAA-MM-DD.csv` — muestra de la cinta

El mismo permiso de escritura de Actions vale para los dos workflows. No se pisan entre sí si no corren a la vez: cada uno restaura la rama y la vuelve a guardar entera.

# Piloto en vivo seg_v1

Ocho estrategias del libro de papel seg_v1, con 300 USDC y 0,35% de riesgo por operación (1,05 USDC por R). El motor corre poco después del cierre de la vela de 1h: lo lanza el vigilante entre el minuto 5 y el 15, y si ese turno no está, los crons de respaldo de los minutos 42 y 55 (`.github/workflows/seg_live.yml`). Si una hora no llegó a correr, la pasada siguiente recupera las velas de 1h (y las de 4h que cierran en esa hora) cuya señal cerró hace 2 horas o menos. La entrada recuperada usa el stop y el TP de la vela de señal, pero se envía al precio de mercado. Si ese precio ya cruzó el stop o el objetivo, si el R:R que queda es menos del 75 % del R:R de diseño del preset (`tpx/ksl`; X1 diseña 1:1), o si la caminata del paper ya habría cerrado la operación, no se abre y queda anotada. Un fallo de envío, o de lectura de la wallet, no cierra la vela: se reintenta mientras sigan las 2 horas, y el aviso sale una sola vez. Antes del POST la reserva queda marcada como posteada; si esa pasada muere sin guardar `sent`, no se vuelve a enviar a ciegas. En ensayo queda como incierta, con un solo aviso. En real solo se reenvía una vez, y solo si la wallet no tiene la moneda. Una orden post-only no se reenvía: queda incierta. Un rechazo definitivo (HTTP 400) quita la marca de posteada para que el reintento normal siga. La primera pasada no avisa de horas anteriores al primer `bars_done` (ni de las anteriores a esa pasada, si todavía no hay ninguna). Antes de enviar se reserva la entrada en `detector-state`; si otra pasada la tiene y no han pasado 15 minutos, no se manda otra y se avisa una vez. Si la reserva caduca sin envío, la siguiente pasada puede tomarla. Un fallo al subir la reserva se reintenta como un fallo de envío. Una señal con más de 2 horas de retraso se da por perdida. Cada descarte o pérdida escribe `signal_skipped` o `signal_missed` en `seg_live/events.jsonl` y avisa una vez por el mismo webhook que el vigilante (`source: seg_guard`). Si `bars_done` tiene un hueco de horas, también queda un `hour_gap`. Las de 4h solo abren en la hora en que esa vela acaba de cerrar, o en la recuperación de esa hora. La señal es la del paper: se confirma al cierre y la entrada de referencia es la apertura de la vela siguiente. El stop, el objetivo y el plazo salen del mismo ATR(14) y del mismo preset (X1, X2 o X3).

Por defecto es **ensayo**: arma el JSON, lo escribe en el registro y no hace POST. Las primeras 24–48 h deben quedarse así.

No guarda claves del exchange ni la URL del webhook. El estado (posiciones, R, ids ya enviados, fills estimados) vive en `seg_live/` de la rama `detector-state`. Ese guardado no borra `copy_hl/` ni el paper, y el guardado del paper tampoco borra `seg_live/`.

Quedan fuera: MEM_RV5_SHORT, MAJ_ICHI_LONG, MID_RV5_LONG, MAJ_KMR_SHORT, MAJ_ST_SHORT, MEM_ICHI_SHORT y MID_MACD_SHORT. No hay filtro de régimen de BTC. Como mucho 6 posiciones, y una sola por moneda. El kill mira el realizado en USDC desde su máximo, no desde el inicio: a **−70R** (73,5 USDC con el riesgo actual) no se abren más entradas. A **−45R** sale un aviso, una vez por caída, y no cambia el tamaño. No hay paso intermedio de reducir el riesgo. Las abiertas siguen hasta su salida. Para reanudar hay que cambiar `SEG_KILL_RESET`: el máximo pasa a ser el realizado de ese momento. El umbral en dólares se mueve si se cambia `risk_pct`, porque −70R se divide por el R base de la config. El R de cada cierre vivo resta la comisión de Hyperliquid y, además, 0,035 % por lado de WunderTrading. El apalancamiento de cada orden es el que deja la liquidación aislada más allá de 1,5 veces el stop, nunca por encima del máximo de la moneda. Antes de abrir se mira la wallet, y esa lectura va antes de descargar las velas. Si Hyperliquid responde 429, se reintenta a los 2, 5 y 10 s (o lo que pida Retry-After). El motor se queda en 840 de peso por minuto (el 70 % de 1200) para que el vigilante quepa en el mismo minuto. El peso es el de la documentación: base 20, clearinghouseState 2, candleSnapshot más 1 por cada 60 velas y fundingHistory más 1 por cada 20. La caché de velas vive en el runner (`actions/cache`), no en `detector-state`. Dentro del turno del vigilante el fichero se mantiene entre pasadas. La pasada siguiente pide solo lo nuevo, con un solape de la última vela. La vela en formación no se guarda, pero su apertura sigue siendo la entrada a tiempo. Si la pasada se corta, la caché ya escrita vale para continuar. Sin caché, el vigilante deja hasta 25 min a esa primera pasada, siempre dentro de los 840 por minuto. La primera descarga de funding sale de 45 días antes del arranque del paper; después la caché pide solo lo nuevo. Si una moneda no trae la vela que acaba de cerrar, la hora no da por perdida su señal: se reintenta dentro de las 2 horas y, si sigue fallando, hay un solo aviso `sin_velas`. Una moneda ya evaluada en esa hora no se vuelve a mirar. Si aun así no se lee la wallet, esa entrada no se cierra: se reintenta dentro de las 2 horas, con un solo aviso. Si esa moneda ya está abierta, no se manda otra. La hora de envío es la del POST, no la de la vela. En la pasada siguiente se confirma que la posición existe; si no está, no suma R. Si la wallet sigue con la moneda, no se da por cerrada.

## Qué crear en GitHub

En **Settings → Secrets and variables → Actions**. Sin comillas. No los pongas en el código ni en una issue: el repositorio es público.

Secretos:

| Nombre | Qué es |
| --- | --- |
| `WT_WEBHOOK_URL` | La URL entera del webhook que enseña el cabinet, la que empieza por `https://`. |
| `WT_ACTION_CODES` | JSON con el código de cada acción. Abajo está la forma. |
| `SEG_NOTIFY_URL` | Opcional. Si existe, al final se manda un resumen corto. Si no existe, no pasa nada. |

Variables:

| Nombre | Valor |
| --- | --- |
| `SEG_DRY_RUN` | `true` para ensayar. `false` para enviar de verdad. Si no existe, es ensayo. |
| `SEG_PAUSED` | `true` para no abrir entradas. Las salidas se siguen gestionando. |
| `SEG_KILL_RESET` | Vacía al empezar. Para rearmar el kill switch, pon un texto distinto del anterior. |

En **Settings → Actions → General → Workflow permissions**, elige **Read and write permissions**. Sin eso, el paso que guarda `detector-state` falla con 403.

El cron solo corre cuando este fichero está en `main`.

`WT_ACTION_CODES` es un objeto por moneda del motor (`kPEPE`, no `KPEPE`). Las monedas de un mismo bot repiten los mismos cuatro códigos. En ensayo, el registro escribe una línea por moneda: el par que se mandaría y si los cuatro códigos están, con los valores tapados.

Ejemplo con códigos falsos:

```json
{
  "BTC": {
    "enter_long": "ENTER-LONG_HYPERLIQUID_BTC_SEG_1H_ejemplo",
    "enter_short": "ENTER-SHORT_HYPERLIQUID_BTC_SEG_1H_ejemplo",
    "exit_long": "EXIT-LONG_HYPERLIQUID_BTC_SEG_1H_ejemplo",
    "exit_short": "EXIT-SHORT_HYPERLIQUID_BTC_SEG_1H_ejemplo"
  }
}
```

## Cómo crear el bot en WunderTrading

1. Abre un wallet nuevo de perpetuos en Hyperliquid, solo para este piloto. Conéctalo como perfil de API en WunderTrading. La clave se queda en WunderTrading: no la copies a GitHub.
2. Crea un Signal Bot.
   - **Fuente de la señal** (`signalSource`): `trading_view` u `other`. Las dos aceptan el JSON y no piden una IP fija. No uses `custom`: GitHub Actions cambia de IP en cada ejecución y `custom` exige una IP aprobada. La fuente del bot tiene que ser la misma que la de la URL (`/bot/trading_view` o `/bot/other`).
   - **Formato de alerta** (`alertSettingsType`): `advanced_json`. El tamaño, el stop y el objetivo van en cada aviso, no en el bot.
   - Exchange: Hyperliquid perpetuos, el perfil del wallet nuevo.
   - Pares: hasta 10 por bot. Los códigos de acción son del bot (`ENTER-LONG_HYPERLIQUID_MULTIPLE-PAIRS_<BOT>_1H_<hash>`), no de cada par. Las monedas de un mismo bot repiten esos cuatro códigos en `WT_ACTION_CODES`. El JSON lleva `"pair": "BTC-USDC"` (y `KPEPE-USDC`, `KBONK-USDC`, `KSHIB-USDC`, `KFLOKI-USDC` para las que en el motor empiezan por k minúscula). El mapa está en `pair_codes` de `seg_live/config.json`, con `include_pair` en true. El bot de 3x lleva MEME, BOME, POPCAT y ATOM; el resto se reparte en los otros tres.
   - Apalancamiento **5** y `leverageBy` = **value**. Si lo dejas en `cost`, WunderTrading multiplica el tamaño por el apalancamiento y la posición queda cinco veces demasiado grande. En el wallet de Hyperliquid, el apalancamiento tiene que alcanzar ese 5 donde el mercado lo permita. POPCAT, BOME y MEME llegan a 3; el motor recorta el nocional a ese tope. WIF, kFLOKI, OP, INJ, TIA, LDO y ATOM llegan a 5.
   - `multipleEntries`: false. `swingTrade`: false. `dynamicPair`: false si usas un código por moneda. `maxOpenPositions`: 6.
   - El timeframe del bot (1H) solo entra en el nombre del código. No decide la señal: eso lo hace este programa.
3. En Alertas, copia la URL al secreto `WT_WEBHOOK_URL` y los códigos al secreto `WT_ACTION_CODES`.

## Cómo pasar de ensayo a vivo, y cómo parar

- Ensayo: `SEG_DRY_RUN` en `true`, o sin crear la variable. El registro dice `DRY_RUN` y el código de acción sale como `***`.
- Vivo: pon la variable `SEG_DRY_RUN` en `false`. Hace falta también `WT_WEBHOOK_URL`. Si falta la URL, se queda en ensayo. Las posiciones que solo existieron en el ensayo se archivan y no se les manda un cierre.
- Pausa: `SEG_PAUSED` en `true`. No abre entradas. Las salidas por tiempo sí se mandan, y el stop y el objetivo siguen en el bot.
- Kill switch: al caer −70R desde el máximo el registro lo dice en mayúsculas y el estado queda con `kill_latched` y `kill_reason: dd_pico`. Para seguir, cambia `SEG_KILL_RESET`.

Si un POST sale y la pasada se cae después, el estado se guarda igual y esa vela no se reenvía. Repetir la pasada con el estado ya escrito no manda otra entrada de la misma estrategia, moneda y vela.

## Maker o mercado, por estrategia

La entrada no es la misma para las ocho. Se miró, en las velas públicas de Hyperliquid, si un límite post-only al cierre de la señal se llena dentro de la persecución (0,25%, 3 intentos de 40 s) y qué R habrían tenido las que no llenan si se hubieran tomado a mercado. La comisión es la del nivel base de Hyperliquid: maker 0,015%, taker 0,045%. El R neto resta eso, y el deslizamiento del paper solo en las patas que cruzan el libro. En el estudio, 1R eran 4,5 USDC. El objetivo, si es un límite, paga maker; el stop, el trailing y el plazo pagan taker.

La API solo guarda unas 5000 velas de cada intervalo: 1 minuto unos 3,5 días, 5 minutos unos 18 días (desde el 27 nov 2026) y 15 minutos unos 52 días. Dos minutos caben en la vela de 1m, pero en esos 3,5 días casi no cierra ninguna operación de 4h. La decisión usa la primera vela de 5 minutos, que es un poco más ancha que los 120 s y por eso infla el fill. Si esa vela sale con fill del 100%, no se ve la selección adversa y se juzga la vela de 5 minutos siguiente: la orden real no sale en el segundo cero. Hace falta ganarle al mercado por al menos 0,03R. Si la ventaja es solo la comisión, se queda en mercado.

| Estrategia | Ventana | n | Fill | R de las que no llenan, a mercado | EV mercado | EV cancelar | EV fallback | Default |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| MID_KMR_SHORT | 5m siguiente | 13 | 100% | — | +0,366 | +0,369 | +0,369 | mercado |
| MID_ICHI_SHORT | 5m siguiente | 31 | 81% | −0,36 | +0,153 | +0,238 | +0,160 | post-only, y si no llena se cancela |
| MAJ_RV2_SHORT | 5m siguiente | 12 | 75% | +1,35 | +1,324 | +0,994 | +1,241 | mercado |
| MAJ_ICHI1H_SHORT | 5m siguiente | 12 | 92% | +1,98 | +0,015 | −0,127 | +0,038 | mercado |
| MEM_KMR_SHORT | 5m al cierre | 16 | 94% | −1,12 | −0,247 | −0,136 | −0,206 | post-only, y si no llena se cancela |
| MEM_RSI_LONG | 5m siguiente | 10 | 30% | +0,98 | +0,581 | −0,104 | +0,585 | mercado |
| MEM_RSI_SHORT | 15m siguiente | 13 | 85% | +1,66 | +0,495 | +0,251 | +0,472 | mercado |
| MID_FUND_SHORT | 15m | 6 | 100% | — | +0,304 | +0,321 | +0,321 | mercado |

En MAJ_RV2, MAJ_ICHI1H, MEM_RSI_LONG y MEM_RSI_SHORT, las que no llegan a llenar son precisamente las buenas (en MAJ_ICHI1H, +1,98R si se hubieran tomado a mercado). Cancelar el límite se las deja fuera. En MID_ICHI y MEM_KMR pasa al revés: las que no llenan habrían perdido, y cancelar mejora el R. MEM_RSI_LONG queda en mercado porque el fallback empata con el mercado y las que escapan valen +0,98R. MID_FUND y MEM_RSI_SHORT tienen poca muestra en 5m; no se les cambia el default por una diferencia de comisión.

Cada entrada maker anota después, con velas de 1 minuto, si estima fill o miss (`seg_live/fills.jsonl`, `estimado: true`). Con eso se puede repetir la cuenta cuando haya más días. El script es `python3 -m seg_live.maker_study` si la caché de velas está en `SEG_CACHE`.

Los números de cada estrategia están en `execution` de `seg_live/config.json`. Cambiar ahí `order_type` y `after_max_attempts` cambia la orden de la siguiente pasada.

## Qué manda el JSON, y qué Hyperliquid no hace

X1 y X2 cierran el 100% en un solo objetivo. El preset del paper no parte el tamaño entre TP1 y TP2, así que el aviso lleva un solo `takeProfits` con `portfolio` 1. X3 no lleva objetivo fijo: lleva el stop inicial (2,5 ATR) y un trailing que se activa a 0,5 ATR y sigue a 3 ATR, que es la geometría del paper.

Un bot de varios pares no acepta el precio absoluto del stop. Se manda `stopLoss.priceDeviation`, la fracción `|entrada − stop| / entrada` de la entrada prevista. Si el fill real no es esa entrada, el nivel absoluto se desplaza con el fill. El mínimo del webhook es 0,1%.

El stop sale como mercado (`stopLossOrderType: market`) y el aviso pide `placeConditionalOrdersOnExchange: true`. La documentación de WunderTrading solo coloca esas órdenes condicionales en el exchange en BYBIT-SWAP y BINANCE-FUTURES. En Hyperliquid lo más cercano es el monitor de WunderTrading: vigila el precio y, al tocarlo, manda un mercado. No es un stop nativo en el libro de Hyperliquid.

El objetivo va como `best_bid_ask_limit`, que es el único límite que el esquema admite para una salida. La guía de alertas dice que el post-only no se aplica a las salidas, así que no se promete un maker en el TP. El cierre por tiempo es un mercado con `reduceOnly: true`. La entrada no lleva `reduceOnly`, porque si no, no abre.

El tamaño va en `amountPerTrade` con `amountPerTradeType: base` (monedas del perp, redondeadas hacia abajo a los decimales de Hyperliquid). Si el cabinet rechaza `base` en un bot de varios pares, cambia `amount_type` en `seg_live/config.json` a `contracts`: en estos perpetuos el contrato es la moneda. El nocional de cada posición no pasa de 5 veces los 300 USDC. Si tras el tope y el redondeo el tamaño es cero o el nocional no llega a 10 USDC, se salta y queda en el registro.

El libro de R sigue la vela cerrada del marco (1h o 4h), como el paper. El monitor puede ejecutar el stop dentro de la vela, antes de que este programa lo anote.

Una entrada de mercado (MAJ_RV2_SHORT, precios de ejemplo, código ya tapado):

```json
{"code":"***","pair":"BTC-USDC","orderType":"market","amountPerTradeType":"base","amountPerTrade":1.25,"leverage":5,"stopLoss":{"priceDeviation":0.04},"stopLossOrderType":"market","placeConditionalOrdersOnExchange":true,"reduceOnly":false,"takeProfits":[{"priceDeviation":0.08,"portfolio":1}],"takeProfitOrderType":"best_bid_ask_limit"}
```

Una entrada post-only (MID_ICHI_SHORT o MEM_KMR_SHORT) añade la persecución:

```json
{"code":"***","pair":"KPEPE-USDC","orderType":"best_bid_ask_limit","orderTypeSettings":{"postOnly":true,"maxAttempts":3,"afterMaxAttemptsReached":"cancel","maxChaseDistance":0.0025},"amountPerTradeType":"base","amountPerTrade":1.25,"leverage":5,"stopLoss":{"priceDeviation":0.04},"stopLossOrderType":"market","placeConditionalOrdersOnExchange":true,"reduceOnly":false,"takeProfits":[{"priceDeviation":0.08,"portfolio":1}],"takeProfitOrderType":"best_bid_ask_limit"}
```

Una salida por tiempo:

```json
{"code":"***","pair":"BTC-USDC","orderType":"market","reduceOnly":true,"amountPerTradeType":"base","amountPerTrade":1.25}
```

El stop y el objetivo no generan otro cierre: si la vela los toca, el programa anota el R y no manda una segunda orden. X3, al no tener objetivo fijo, no lleva `takeProfits`; lleva `trailingStop` con `activation` y `execute`.

# Vigilante de SL

En Hyperliquid, a través de WunderTrading, el stop no es una orden nativa del libro. Es un monitor de WunderTrading que, al tocar el nivel, manda un mercado. Si ese monitor falla, la posición se queda sin stop. El vigilante (`.github/workflows/seg_guard.yml`) mira la wallet del piloto y, si el mark ya pasó el stop y la posición sigue abierta, manda él el cierre.

No usa claves del exchange. Lee la API pública (`clearinghouseState` y el `markPx`). La wallet por defecto es `0x9Cb0dBA8502a08085eae4D65B19d165190AeCDEA`. Se cambia con la variable `SEG_WALLET`.

## Qué hace

Cada turno dura unas 5 h 45, como el paper de copy_hl, y al salir encola el siguiente. Un cron cada 30 minutos cubre un turno que no llegó a encolarse. No hay dos vigilantes a la vez: si uno sigue, el siguiente espera. Si el turno dura menos de 10 minutos (un fallo al arrancar, por ejemplo), no encola otro: eso quemaba minutos de Actions en un bucle de un minuto. Lo vuelve a levantar el cron.

El cron horario de GitHub no es fiable: en un día el piloto llegó a saltarse casi todas las horas. El vigilante, que sí permanece en marcha, lanza el motor entre el minuto 5 y el 15 de cada hora, dentro del mismo job. El token de Actions no dispara otro workflow, así que no se usa `workflow_dispatch` para el piloto. Quedan dos crons de respaldo, a los minutos 42 y 55, lejos de esa ventana. Una vela ya registrada en `bars_done` no vuelve a mandar su entrada; las salidas sí se siguen gestionando. Las horas saltadas de las últimas 2 horas se recuperan en la pasada siguiente. El envío va al precio de mercado, y solo si el stop y el objetivo siguen teniendo sentido.

Cada 30 segundos:

1. Lee las posiciones reales de la cuenta unificada.
2. Cada 3 minutos refresca `seg_live/state.json` de `detector-state` para saber el stop previsto, el ATR y la regla de salida.
3. Calcula el nivel como lo coloca WunderTrading. El aviso llevó una fracción de la entrada prevista (`priceDeviation`); WT la aplica a la entrada real (`entryPx`). Un fill a 102 con fracción 0,04 deja el stop en 102 × 1,04, no en el precio que tenía el paper. En X3, además, el trailing se activa cuando el precio a favor recorre 0,5 ATR y a partir de ahí el stop queda a 3 ATR de ese extremo, medidos como fracción de `entryPx`. El vigilante solo aprieta el stop con los marks que va viendo: si se pierde un pico entre lecturas, su trailing queda más holgado que el de WT, así que no cierra antes de tiempo.
4. Si el mark ha pasado ese nivel por un 0,10% y la posición sigue así al menos 60 segundos, manda un cierre: código `exit_long` o `exit_short` de esa moneda, mercado, `reduceOnly`, cantidad igual al tamaño real. El 0,10% está por encima del ruido del mark (unos pocos puntos básicos) y muy por debajo de un stop de 1,5–2,5 ATR. Los 60 segundos descartan un pico que vuelve.
5. Un cierre por posición e incidente (moneda, lado y precio de entrada). Si el POST falla, se reintenta en el ciclo siguiente con espera creciente (30 s, 60 s, hasta 5 min) y se avisa una sola vez. Si WunderTrading acepta el cierre y a los 2 minutos sigue abierta, avisa una vez y no manda otro.

También avisa, una vez por incidente, si hay una posición en la wallet que el piloto no tiene (espera 10 minutos, porque la pasada horaria tarda en guardar el estado), si el mark está a menos de un 5% de la liquidación, o si la API no responde durante 3 minutos.

La alerta es un POST al mismo webhook que copy_hl (`COPY_HL_WEBHOOK_URL` y el secreto `COPYHL_WEBHOOK_TOKEN` como Bearer). El cuerpo lleva `source: "seg_guard"`, `type` (`sl_close_sent`, `sl_close_failed`, `orphan_position`, `near_liquidation`, `guard_down`), moneda, lado, tamaño, `entryPx`, `sl`, `mark`, `liquidationPx`, hora y `dry_run`. Va también dentro de `events`, que es como copy_hl envuelve los avisos.

`SEG_DRY_RUN` sigue mandando: en ensayo no hay POST a WunderTrading, solo el registro de lo que haría, y la alerta sale igual con `dry_run: true`. Los códigos de acción se tapan como `***`.

El estado queda en `seg_guard/` de `detector-state` (incidentes y cierres pedidos). Ese guardado no toca `seg_live/`, `copy_hl/`, `signals/` ni `data/`.

## Coordinación con el motor horario

Cuando el vigilante cierra, anota el `event_id` en `seg_guard/state.json`. La pasada horaria lee esa lista y, si el cierre ya se pidió, no manda otro: anota la salida y sigue. También mira la wallet: si la moneda ya no tiene posición real, no reenvía el cierre por tiempo. No reabre esa operación porque la señal sigue ocupada en la simulación del paper hasta que esa operación habría terminado, y el `event_id` ya está registrado.

## Cuatro bots, códigos compartidos y el campo `pair`

WunderTrading limita a 10 pares por bot. El código de acción sale como `ENTER-LONG_HYPERLIQUID_MULTIPLE-PAIRS_<BOT>_1H_<hash>`: es del bot, no del par. Por eso cada aviso, de entrada o de salida, incluye el par.

La documentación oficial no cierra el nombre de esa clave. En [UpsertSignalBot](https://wundertrading.com/docs/rest-api/schemas/upsertsignalbot), `dynamicPair` dice que cada señal nombra el par, y `pairsCodes` es la lista del bot. En una orden de la API el campo es `pairCode` ([SDK](https://github.com/wundertrading/wundertrading-sdk)). La guía de alertas ([JSON](https://help.3commas.io/en/articles/16281112-signal-bot-comprehensive-json-guide), el mismo servicio `wtalerts`) no lista `pair` entre los campos. El cabinet de Hyperliquid enseña `BTC-USDC`, `KPEPE-USDC`, `KBONK-USDC`, `KSHIB-USDC` y `KFLOKI-USDC`. Mandamos `"pair"` con ese texto. Si el ejemplo del cabinet usa otra clave, se cambia `pair_field` en `seg_live/config.json`.

La fuente `other` publica una URL común, `/bot/other`, y el `code` elige el bot. Cuatro bots no exigen cuatro URL. Si el cabinet enseñara una distinta, el secreto opcional `WT_WEBHOOK_URLS` es un JSON `{"BTC": "https://...", "*": "https://..."}`.

En ensayo, cada pasada del motor y cada turno del vigilante imprimen las 30 monedas: `par kPEPE -> KPEPE-USDC códigos=sí` o `códigos=no, faltan ...`. El código en sí no sale.

Para comprobar el campo del par, lanza a mano **Actions → Prueba de par WunderTrading** (no tiene horario).
Manda solo `exit_long` y `exit_short` de cada moneda. `coin` puede ser una lista (`BTC,AVAX,NEAR,MEME`); el par sale del mapa salvo que pidas una sola moneda con valor explícito.
Aborta si esa moneda tiene posición. Ignora el ensayo: es un cierre sin posición abierta.
El registro muestra el HTTP y la respuesta, con el código tapado. En el log del bot se ve si el par cuadra o si WT lo rechaza.

## Límites, y cómo pararlo

Si WunderTrading entero no responde, el cierre del vigilante tampoco sale: los dos usan el mismo webhook. Por eso el margen de la posición conviene que sea aislado, con el apalancamiento ya limitado, y no el margen cruzado de una cuenta grande. El vigilante avisa, no liquida por su cuenta.

Para parar el vigilante: en Actions, cancela el turno que esté corriendo y desactiva el workflow **Vigilante SL seg_v1** (o no lo dejes en `main`). El cron de 30 minutos y el encadenado volverían a arrancarlo mientras el fichero siga en `main` y el workflow esté activo. Pausar el piloto con `SEG_PAUSED` no para el vigilante: si hay una posición abierta, el stop se sigue vigilando. `SEG_DRY_RUN=true` deja los cierres en ensayo.

## Libros de paper SILENCIOSOS: cortos en banda alta de Bollinger 4h

Cuatro libros de paper, solo simulación. No mandan avisos por operación ni avisos de sentimiento;
solo aparecen en el resumen semanal. No tocan el trading real (`SEG_DRY_RUN` sigue en `true`).
Reglas congeladas vigentes: `docs/FROZEN_RULES_v2.md` (sha256 `a1debd135bef85dc6c51a8edbaa8d09df2bf9b8c0f51b071ed17afa8dc503d51`, sustituye a v1 `docs/FROZEN_RULES.md` antes de la primera operación).

| Libro | Regla | Pares | Stop | Objetivo | Salida por tiempo |
|---|---|---|---|---|---|
| `bb_delta_majors` (A) | vela 4h parcial toca banda alta (20, 2.5) + MACD/RSI 1h girando + delta Binance 15m | BTC ETH SOL BNB XRP ADA | 2.0 x ATR 4h | 3R | 768 velas de 15m (8 días) |
| `bb_delta_adx_memes` (B) | igual que A + ADX(14) 4h parcial < 25 | 10 memes | 3.0 x ATR 4h | 2R | 768 velas de 15m |
| `bb_delta_pool` (D) | igual que A | 30 pares | 3.0 x ATR 4h | 2R | 768 velas de 15m |
| `bb_upper_short` (E) | vela 4h cerrada toca banda alta + confirmación 1h en 2 velas | 30 pares | 3.0 x ATR 4h | 2R | 192 velas de 1h |

Cartera, igual en los cuatro: 10.000 USDC, riesgo fijo 25 USDC por operación (0,25 %), máximo 10 posiciones
abiertas (la señal que llega con el libro lleno se descarta), nocional bruto máximo 5 x equity marcada,
stop diario -4,5 % de la equity de inicio del día UTC (sin entradas nuevas el resto del día).
Costes: 0,10 % por lado en majors/midcaps y 0,16 % en memes, más funding real de Hyperliquid.
Señales con velas públicas de Binance USDT-M; entradas y salidas con precios de Hyperliquid, con el stop
como distancia relativa del ATR de Binance. Si faltan datos de Binance se omiten las señales nuevas.

Criterios de revisión (solo se registran en `portfolio.review` de cada `open.json` y en el log; no paran nada solos):
revisión a las 40 operaciones cerradas y luego a 60, 80 y cada 20 más, con pausa propuesta si PF < 1,0;
pausa propuesta si el drawdown marcado supera el 15 %; paso a real solo planteable con 80 o más operaciones,
PF > 1,2 y sin pausas, y siempre por decisión explícita de Yarith.

Desviaciones conocidas: el workflow corre cada hora, así que cada pasada reproduce en orden las velas de 15m
cerradas desde la última; los precios son los mismos, solo el registro llega con retraso (hasta ~1 h).
La equity marcada del stop diario incluye realizado, no realizado y costes, pero no el funding acumulado
de las posiciones abiertas (sí se incluye al cerrarlas).
