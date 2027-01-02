# pineforge-release

The **full PineScript v6 → deterministic backtest** product image: the
[`pineforge-engine`](https://github.com/pineforge-4pass/pineforge-engine) pure
runtime **plus** the bundled [`pineforge-codegen`](https://pypi.org/project/pineforge-codegen/)
transpiler. Run a `.pine` file in, get trades out — no hosted API, source never
leaves the box.

## See a backtest

All you need is [Docker](https://docs.docker.com/get-docker/). Copy the two blocks into a
terminal, one after the other (on Windows, see [below](#on-windows-and-on-a-mac)). The first
one makes a folder and fetches an example strategy and a made-up week of prices from our
[tutorial](https://github.com/pineforge-4pass/pineforge-engine/tree/main/tutorial). You
need it once; files of these names that are there already stay as they are.

```bash
mkdir -p pineforge-try && cd pineforge-try
[ -e strategy.pine ] || curl -fsSL -o strategy.pine https://raw.githubusercontent.com/pineforge-4pass/pineforge-engine/main/tutorial/macd/strategy.pine
[ -e ohlcv.csv ] || curl -fsSL -o ohlcv.csv https://raw.githubusercontent.com/pineforge-4pass/pineforge-engine/main/tutorial/data/made_up_15m_7d.csv
```

The second one runs the backtest and prints the result. The first run also downloads the image.

```bash
docker run --rm \
  -v "$PWD/strategy.pine:/in/strategy.pine:ro" \
  -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" \
  ghcr.io/pineforge-4pass/pineforge-release > report.json
grep -o '"summary":{[^}]*}' report.json
```

The last line shows the number of trades, the wins and losses, the net profit and the
largest drawdown. `report.json` holds the rest: every trade with its prices, the
statistics and the equity curve.

**Which market is your file from?** [Say which market it is](#say-which-market-it-is)
before you run a file of your own. The prices here are made up, for a coin that trades
round the clock, and the image takes every file for one until you say otherwise. A
future's or a share's days, weeks and months can then be wrong, and beside a second
price file too early.

**Docker keeps the image that it has fetched once.** To get a new version, fetch it again:
`docker pull ghcr.io/pineforge-4pass/pineforge-release`. The report names the version of
the engine that has run, as `version_string`.

**To run the same script more than once,** with other prices or other inputs, compile it
one time, into a folder that has the version in its name:

```bash
mkdir compiled-2.0.4
docker run --rm --user "$(id -u):$(id -g)" \
  -e PINEFORGE_BUILD_ONLY=1 -e PINEFORGE_WORK_DIR=/work \
  -v "$PWD/strategy.pine:/in/strategy.pine:ro" \
  -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" \
  -v "$PWD/compiled-2.0.4:/work" \
  ghcr.io/pineforge-4pass/pineforge-release:2.0.4
```

On Linux `--user` is needed: without it the image can't write into your folder. Then run it
from there. In our test that took 0.28 seconds each time, in place of 5.0:

```bash
docker run --rm \
  -v "$PWD/compiled-2.0.4:/work:ro" \
  -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" \
  --entrypoint /opt/pineforge/bin/pineforge-run \
  ghcr.io/pineforge-4pass/pineforge-release:2.0.4 \
  --so /work/strategy.so --ohlcv /in/ohlcv.csv > report.json
```

For other prices put another `ohlcv.csv` in the same place. **The settings of a run, such
as `-e PINEFORGE_OVERRIDES`, have no effect in either of these two commands, and nothing
says so:** in our test a commission wasn't charged, and a loss of 459.37 looked like a
profit of 33.51. Write them at the end of the second command instead, behind
`--ohlcv /in/ohlcv.csv`: `--inputs '{"Fast Length": "8"}'`,
`--overrides '{"commission_type": "percent", "commission_value": 0.5}'`, `--script-tf 60`,
or `--syminfo /in/market.json` with that file handed in by one more `-v`.

**Compile your strategies again after every update of the image,** and whenever you have
changed the script, each time into a new folder. A compiled strategy carries the engine
inside: one from 2.0.0 or 2.0.1 runs in 2.0.4 without a word and goes on calculating with
the old engine. One from 1.16.0 is refused, and the reason stands in `report.json`. If you
always run from the `.pine` file, as in the second block, you only have to fetch the new
image. From 2.0.2 to 2.0.4 nothing has to be compiled again: the engine is the same. **Never
compile a strategy again while it runs live:** its ledger goes on only with the file with
which it began.

To see a report as a page, with the curve and the list of trades, fetch this one file.
Open it with a double click and choose your `report.json`. It works without the internet,
and the report stays on your computer:

```bash
curl -fsSLO https://raw.githubusercontent.com/pineforge-4pass/pineforge-release/main/viewer/report.html
```

A container started with `--read-only` needs a folder on a disk, because a run writes
its temporary files there and refuses a folder in memory such as `--tmpfs /tmp`. Add
`--mount type=volume,dst=/var/tmp -e TMPDIR=/var/tmp`.

## Run your own script

Put your own two files into that folder, under the same names, and give the second block
again. On Windows give only the last two lines of the block there.

- **`strategy.pine`** — a PineScript v6 strategy (`//@version=6`). Any other version is
  refused with exit code 5. Open an older script in TradingView's Pine Editor, convert
  it to version 6 there, save it and run it again.
- **`ohlcv.csv`** — a header row `timestamp,open,high,low,close,volume`, then one
  bar per row; `timestamp` is UNIX milliseconds (UTC). A file from TradingView's
  "Download chart data" works as it is: show the volume on the chart before you export
  it, and choose either UNIX timestamps or dates with a time for the time column.
  If your script asks for a longer timeframe, it has only the days that this file covers.
  TradingView also has the days before them. So a 200-day average is empty until 200 days
  have passed, and the script trades later or not at all. A file that begins earlier helps.
  Each of these days is also made from this file's bars. For a share, a future or an index
  it can close at another price than the exchange's own day. Then the script can trade
  differently, and no message says so:
  [give the exchange's daily bars, too](#the-exchanges-own-daily-bars).
- **stdout** is the JSON report (`summary`, `trades`, `metrics`, `equity_curve`,
  `fingerprint`, ...); progress lines go to stderr, so the redirect above stays clean.

To find out whether a script is accepted, you need no prices:

```bash
docker run --rm -e PINEFORGE_TRANSPILE_ONLY=1 \
  -v "$PWD/strategy.pine:/in/strategy.pine:ro" \
  ghcr.io/pineforge-4pass/pineforge-release > /dev/null
```

If something in it is refused, this prints an error with the reason. If there is no
error, the script is accepted.

**Some forms of a request give a wrong value or an empty array in 2.0.2, 2.0.3 and 2.0.4,
whose converter is the same, and nothing warns of it.** If your script calls `request.security()`,
look at the first rows of
[this list](https://github.com/pineforge-4pass/pineforge-codegen-oss/issues/867): each
says how such a call looks and what helps until a new converter comes.

## Say which market it is

Unless you say otherwise, the image counts prices in steps of 0.01 and takes a coin
that trades around the clock, in UTC. That fits some coins. It doesn't fit a currency
pair: a fill at 1.08435 would be booked at 1.08. When your prices lie between two such
steps, the run tells you so, but only as long as you name no step yourself. Nor does it
fit a market with trading hours: until you name them, the days, weeks and months that a
script asks for can be wrong, and beside a second price file too early
([Name your market](https://github.com/pineforge-4pass/pineforge-engine/issues/1807)).
The report says only which hours it took. Write the facts of your market into a small
file, `market.json`, and name it in the command. For a currency pair:

```json
{"type": "forex", "currency": "USD", "mintick": 0.00001, "pointvalue": 1, "session": "1700-1700", "timezone": "America/New_York"}
```

```bash
docker run --rm \
  -v "$PWD/strategy.pine:/in/strategy.pine:ro" \
  -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" \
  -v "$PWD/market.json:/in/market.json:ro" \
  -e PINEFORGE_SYMINFO=/in/market.json \
  ghcr.io/pineforge-4pass/pineforge-release > report.json
```

| Market | `market.json` |
|--------|---------------|
| A future on a stock index | `{"type": "futures", "currency": "USD", "mintick": 0.25, "pointvalue": 50, "mincontract": 1, "session": "1700-1600", "timezone": "America/Chicago"}` |
| A gold future | `{"type": "futures", "currency": "USD", "mintick": 0.1, "pointvalue": 100, "mincontract": 1, "session": "1800-1700", "timezone": "America/New_York"}` |
| A US share | `{"type": "stock", "currency": "USD", "mintick": 0.01, "pointvalue": 1, "mincontract": 1, "session": "0930-1600", "timezone": "America/New_York"}` |
| A coin whose price moves in steps of 0.01, such as ether | `{"type": "crypto", "currency": "USD", "mintick": 0.01, "pointvalue": 1, "mincontract": 0.00001, "session": "24x7", "timezone": "UTC"}` |

- `type` is the kind of market, the word that a script reads in `syminfo.type`. Every
  market of a crypto exchange, spot, perpetual or index, is `"crypto"`. A commodity that
  is traded as a CFD is `"cfd"`. Everything else is written as its own kind: `"stock"`,
  `"fund"`, `"dr"` (a depositary receipt), `"futures"`, `"forex"` or `"index"`. So
  `syminfo.type == "crypto"` is true for a perpetual contract, too. Without `type` a
  script reads `"crypto"`.
- `tickerid` is the symbol with its exchange, for example `"EXCHANGE:TICKER"`. A script
  reads all of it in `syminfo.tickerid` and what stands behind the colon in
  `syminfo.ticker`. Without it a script reads `"UNKNOWN"` in both.
- `currency` is what the prices are in. A script reads it in `syminfo.currency`. Without
  it, `"USD"`.
- `currency_rates` holds the rates between two currencies. A strategy whose account is in
  another currency than the prices (`currency` in `strategy()`) needs one:
  `"currency_rates": [{"from": "USD", "to": "TWD", "times": [0], "rates": [31.5]}]` is one
  rate for the whole run. Without it the run counts one to one and doesn't say so. For
  rates of each day see
  [the engine's manual](https://github.com/pineforge-4pass/pineforge-engine/blob/main/docs/pages/configuration.md#rates-between-any-two-currencies).
- `mintick` is the smallest step of the price. Take it from your exchange, above all for a
  cheap coin: with a step of 0.01 a coin of 0.02 dollars goes in and out at 0.02 all the
  time, and one of 0.00001 never trades.
- `pointvalue` is what one unit earns when the price rises by 1. Without it, 1.
- `mincontract` is the smallest number of units an order can have. Without it a size in
  percent or in money keeps its first six digits, such as 12.3457 shares.
- `session` holds the trading hours, in the local time of `timezone`. Hours without
  days mean Monday to Friday.
- `session_holidays` names the days off and `session_corrections` the days with other
  hours, here for a US share over November and December 2025:
  `"session_holidays": [20251127, 20251225], "session_corrections": [[20251128, "0930-1300"], [20251224, "0930-1300"]]`.
  Give both or neither: a short day that a list leaves out shows its daily value only on
  the next trading day. A holiday on which your market still trades for some hours is a short
  day if the exchange has a daily bar of that date: give its hours, too, as for Good Friday
  2026 on Chicago's index futures, which traded until 8:15. By its date alone a week can show
  its close before it is over. If the exchange counts such hours for the next trading day, as
  on Memorial Day there, the date stays a day off.
- `variable_tick_size` is for a market whose price step grows with the price, such as
  Korean and Taiwanese shares. It takes TradingView's table as one text: a step, the price
  up to which it applies, the next step, and so on, for Taiwan's shares
  `"0.01 10 0.05 50 0.1 100 0.5 500 1 1000 5"`. The table alone isn't enough: say `mintick`,
  too, the step at your share's price. The script and its orders use that one throughout the
  run. With the table alone it is 0.01, and fills can lie at prices that the market doesn't
  have.

For `type` use the words above. TradingView shows the other values in the symbol's
information window. The engine's page
has [all fields](https://github.com/pineforge-4pass/pineforge-engine/blob/main/docker/README.md#instrument-metadata-pineforge_syminfo).

## On Windows and on a Mac

Install [Docker Desktop](https://docs.docker.com/desktop/) and start it. On a Mac, the
commands on this page then work in the Terminal as they stand. On Windows, open
PowerShell in an empty folder. There the two blocks are one; files of these names
that are there already stay as they are.

```powershell
if (-not (Test-Path strategy.pine)) { curl.exe -fsSL -o strategy.pine https://raw.githubusercontent.com/pineforge-4pass/pineforge-engine/main/tutorial/macd/strategy.pine }
if (-not (Test-Path ohlcv.csv)) { curl.exe -fsSL -o ohlcv.csv https://raw.githubusercontent.com/pineforge-4pass/pineforge-engine/main/tutorial/data/made_up_15m_7d.csv }
docker run --rm -v "$PWD/strategy.pine:/in/strategy.pine:ro" -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" ghcr.io/pineforge-4pass/pineforge-release | Set-Content report.json
(Select-String '"summary":\{[^}]*\}' report.json).Matches.Value
```

Put the other commands into one line as well, without the `\` at the line ends. Write
`curl.exe` for `curl`, `| Set-Content report.json` for `> report.json`, and `> $null` for
`> /dev/null`: with a plain `>`, Windows PowerShell saves the report in a form that many
programs can't read. The commands for running a script more than once have no `--user`
there:

```powershell
mkdir compiled-2.0.4
docker run --rm -e PINEFORGE_BUILD_ONLY=1 -e PINEFORGE_WORK_DIR=/work -v "$PWD/strategy.pine:/in/strategy.pine:ro" -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" -v "$PWD/compiled-2.0.4:/work" ghcr.io/pineforge-4pass/pineforge-release:2.0.4
docker run --rm -v "$PWD/compiled-2.0.4:/work:ro" -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" --entrypoint /opt/pineforge/bin/pineforge-run ghcr.io/pineforge-4pass/pineforge-release:2.0.4 --so /work/strategy.so --ohlcv /in/ohlcv.csv | Set-Content report.json
```

## Find better inputs, ask a question

- The image also holds our optimiser,
  [`pineforge-hpo`](https://github.com/pineforge-4pass/pineforge-hpo). It runs a script
  with many values for its inputs. The first step is
  `docker run --rm ghcr.io/pineforge-4pass/pineforge-release hpo compile --help`.
  Then run a search in the folder that holds your study (Linux, a Mac, or WSL on
  Windows). **Have you searched with 2.0.3 or an older version and more than one worker,
  and does your script use `timestamp`? The setting that came out as the best may be a
  wrong one:**
  [what to do](https://github.com/pineforge-4pass/pineforge-hpo/releases/tag/v2.0.4).

  ```bash
  docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/work" -w /work \
    ghcr.io/pineforge-4pass/pineforge-release:2.0.4 hpo run study.json --study-dir my-study > /dev/null
  ```

  The warnings come on the screen; the best settings lie in `my-study/study.json`, under
  `best`.

- A script that is refused, a result that differs from TradingView, or a question this
  page leaves open: [write to us](https://github.com/pineforge-4pass/pineforge-engine/issues/new/choose).

## Versions and settings

`latest` is the newest stable release; pin one with `:X.Y.Z` (see
[Image tags](#image-tags)). Docker keeps the image it has fetched once;
`docker pull ghcr.io/pineforge-4pass/pineforge-release` gets the newest. The image is
multi-arch (`linux/amd64`, `linux/arm64`).

### Knobs, modes and exit codes

The entrypoint (`docker/entrypoint.sh`) is configured by mounts and `-e` variables:

| Input | Effect |
|-------|--------|
| `/in/strategy.pine` | PineScript v6 source, transpiled in the container (preferred). |
| `/in/strategy.cpp` | A pre-transpiled translation unit, used when there is no `.pine`, with a matching `PINEFORGE_STRATEGY_CPP_SHA256` required by default. Provide exactly one of the two. |
| `-e PINEFORGE_TRANSPILE_ONLY=1` | Transpile `/in/strategy.pine` and print the C++ on stdout; no compile, no backtest, no OHLCV needed. |
| `-e PINEFORGE_INPUTS='{"Fast Length": "8"}'` | `input.*()` name → value overrides. |
| `-e PINEFORGE_OVERRIDES='{"default_qty_value": "5"}'` | `strategy()` header overrides (`initial_capital`, `commission_value`, `pyramiding`, ...). |
| `-e PINEFORGE_INPUT_TF`, `PINEFORGE_SCRIPT_TF` | Chart and strategy timeframe (`1`, `5`, `15`, `60`, `D`, ...). Unset input timeframe = detected from the bar timestamps; the script timeframe must be coarser than or equal to it. |
| `-e PINEFORGE_BAR_MAGNIFIER`, `PINEFORGE_MAGNIFIER_SAMPLES`, `PINEFORGE_MAGNIFIER_DIST` | Bar magnifier: `true` switches it on, `false` off. Without the variable the script's `use_bar_magnifier` decides. The other two are the sub-bar sample count (≥ 2, default 4) and the distribution (`uniform`, `cosine`, `triangle`, `endpoints` (default), `front_loaded`, `back_loaded`). |
| `-e PINEFORGE_TRADE_START_MS`, `PINEFORGE_CHART_TZ`, `PINEFORGE_MAGNIFIER_VOLUME_WEIGHTED`, `PINEFORGE_SYMINFO`, `PINEFORGE_BENCH` (+ `_WARMUP`, `_REPEATS`) | Optional run knobs; the comments in `docker/entrypoint.sh` say what each does. |
| `-e PINEFORGE_SYMBOL_FEEDS=/in/symbols/symbols.json` | Other symbols' bars for `request.security` on another symbol; see [Other symbols' bars](#other-symbols-bars-pineforge_symbol_feeds). |

| Exit code | Meaning |
|-----------|---------|
| `0` | Success (JSON report on stdout, C++ in transpile-only mode, or empty build-only stdout). |
| `2` | A required input mount is missing, a setting is refused at the start, or the mounted C++ is refused for lack of a matching `PINEFORGE_STRATEGY_CPP_SHA256`. |
| `3` | The generated C++ failed to compile, or copying the mounted C++ or binding the request-feed inventory failed. |
| `4` | A backtest, compile-guard or build-only request/manifest failure; a structured `{"engine":"pineforge","error":"...","code":"<code>","args":{...}}` is printed on stdout (for example when `PINEFORGE_SCRIPT_TF` is finer than `PINEFORGE_INPUT_TF`). |
| `5` | The transpile failed (unsupported construct, syntax error or a script that is not PineScript v6). |

To see what a given image contains, read its labels (or the `PINEFORGE_*`
variables listed under [Why this repo exists](#why-this-repo-exists)):

```
docker inspect --format '{{ index .Config.Labels "io.pineforge.engine.version" }} {{ index .Config.Labels "io.pineforge.codegen.version" }}' \
  ghcr.io/pineforge-4pass/pineforge-release:latest      # engine and converter, always the same version
```

### Other symbols' bars (`PINEFORGE_SYMBOL_FEEDS`)

A script that calls `request.security` on another symbol (`"BINANCE:ETHUSDT"`,
or an `input.symbol`) reads that symbol's own bars, never the chart's. Without
them, or when the index lacks the requested symbol string or timeframe, the run
stops where the request's value is read: exit `4`, with
`{"engine":"pineforge","error":"request.security(...) at line N: no data is pinned for this request, and its value was read","code":"<code>","args":{...}}`
on stdout. The image installs those bars from the JSON index that
`PINEFORGE_SYMBOL_FEEDS` names (the harness's `--symbol-feeds`).

```json
{"symbols": {
  "BINANCE:ETHUSDT": {
    "syminfo": {"tickerid": "BINANCE:ETHUSDT", "type": "crypto", "currency": "USDT",
                "mintick": 0.01, "session": "24x7", "timezone": "UTC"},
    "feeds": {"240": "ethusdt-240.csv", "1D": "ethusdt-1D.csv"}}}}
```

```bash
docker run --rm \
  -v $(pwd)/strategy.pine:/in/strategy.pine:ro \
  -v $(pwd)/btcusdt-240.csv:/in/ohlcv.csv:ro \
  -v $(pwd)/symbols:/in/symbols:ro \
  -e PINEFORGE_SYMBOL_FEEDS=/in/symbols/symbols.json \
  ghcr.io/pineforge-4pass/pineforge-release > report.json
```

- A key is the exact string the script passes at run time, exchange prefix and
  suffix included: `BINANCE:ETHUSDT`, `ETHUSDT` and `BINANCE:ETHUSDT.P` are three
  symbols.
- `feeds` holds one feed per timeframe the script requests, a `.bin` file or a CSV in the format of
  `/in/ohlcv.csv`, with paths relative to the index. Timeframes use the engine's
  spelling: whole minutes as a bare integer (`"240"`, not `"4h"`), else
  `<n>D|W|M|S`, a bare `D`/`W`/`M`/`S` meaning `1D`/`1W`/`1M`/`1S`. Nothing is
  aggregated: a `240` feed does not serve a `D` request, and a `1` feed serves
  only a `1` request.
- `syminfo` is the symbol's catalog object: its `type`, `timezone`, `session`,
  `currency` and `mintick` are what `syminfo.*` reads inside the request.
  `type` takes [the same words](#say-which-market-it-is) as the chart's.
  A market with days off takes `session_holidays` and `session_corrections` here, too.
- The chart can be its own input or be cut from finer bars (`PINEFORGE_SCRIPT_TF` above
  the input timeframe). The number of symbols and of feeds has no limit unless you set
  one: `PINEFORGE_MAX_SYMBOL_FEEDS=N` allows N of each, and `0` means no limit.
- An index or feed the harness cannot install fails the run before it starts:
  exit `4`, one `{"engine":"pineforge","error":"--symbol-feeds: ...","code":"symbol_feeds_refused","args":{"reason":"..."}}` line (for example, a harness refusal).
- What was installed is recorded as `applied_runtime.symbol_feeds`, so the
  fingerprint digest differs from a run without it. Unset, the report is what it
  was without the variable.

The engine's [`docker/README.md`](https://github.com/pineforge-4pass/pineforge-engine/blob/main/docker/README.md)
has the full contract: bar close times (`time_close` for a session-bound
symbol), warm-up history, the merge rule and its refusals.

### The exchange's own daily bars

A script on a 15-minute chart can ask for the day of its own market, as in
`request.security(syminfo.tickerid, "1D", close)`. Without a file of days the run makes
each one from the bars in `/in/ohlcv.csv`, and it closes with the last of them. A share's
own day can close at another price, by the closing auction, and a future's by the
settlement price. Then the script can trade differently, and no message says so. A market
that has neither, such as a coin or a currency pair, doesn't need this file.

Put the exchange's daily bars into `symbols/chart-1D.csv`, with the columns of `ohlcv.csv`.
**The `timestamp` of a day is the moment at which it opens,** in UNIX milliseconds: 9:30 in
New York for a US share; for an index future 17:00 in Chicago, on the evening before the
date of that day. Its trading date at 0:00 by the exchange's own clock is as good, and for
index futures in Osaka, Taiwan and Hong Kong better. With the date of that evening a script
can see the close of a day before the day is over, and no message says so. If you don't know
how your file is made, leave it out: each day then closes with your last bar, and none shows
too early. [Files that still show one too early](https://github.com/pineforge-4pass/pineforge-engine/issues/1807)
stand on our list. Name the file in `symbols/symbols.json`:

```json
{"symbols": {}, "own_feeds": {"1D": "chart-1D.csv"}}
```

```bash
docker run --rm \
  -v "$PWD/strategy.pine:/in/strategy.pine:ro" \
  -v "$PWD/ohlcv.csv:/in/ohlcv.csv:ro" \
  -v "$PWD/market.json:/in/market.json:ro" \
  -v "$PWD/symbols:/in/symbols:ro" \
  -e PINEFORGE_SYMINFO=/in/market.json \
  -e PINEFORGE_SYMBOL_FEEDS=/in/symbols/symbols.json \
  ghcr.io/pineforge-4pass/pineforge-release > report.json
```

`market.json` [says which market it is](#say-which-market-it-is), with its hours. Weeks and
months are made of these days, unless you give them a file of their own, such as
`"1W": "chart-1W.csv"`. The report shows each of them under `applied_runtime.own_feeds`, with
the number of its bars.

## Moving to 2.0.0

The old version stays available as `ghcr.io/pineforge-4pass/pineforge-release:1.16.0`.

**What you have to change**

- Hours without days: `1700-1600` now means Monday to Friday; 1.16.0 read it as every day. If your market trades at the weekend, name the days, `1700-1600:1234567`, or write `24x7`.
- Corn, wheat, soybeans: write `1900-0745U0830-1320`, as TradingView does. With the comma (`1900-0745,0830-1320`) Friday evening counts as open, too, and a backtest warns; with the days behind it (`1900-0745,0830-1320:23456`) Friday evening is open and Sunday's is shut.
- The variable `PINEFORGE_TV_COMPAT` is gone. A run that still sets it stops with exit code 2, and the error names the three settings to give in its place.
- These calls ran with 1.16.0 and now stop the run, with exit code 4 and an error that names the call:
  - an order with an empty ID;
  - an ID that waits in one direction and is called again in the other: cancel the first order, or use another ID;
  - a size below zero that the script works out, in `strategy.entry` or `strategy.order`;
  - a `qty_percent` of 0 or less, or above 100;
  - a limit of 0 or less in a `strategy.risk` call: leave the call out if you want no limit;
  - a requested timeframe of more than 1440 minutes: write `D`, `W` or `M`.
- Some mistakes that 1.16.0 let pass are now refused before the run, with exit code 5, such as a `strategy.exit` without any price.

**What counts differently now**

- Orders, margin calls and risk limits follow TradingView more closely, so trades can differ from those of 1.16.0.
- A script that declares `use_bar_magnifier = true` runs with the bar magnifier; with 1.16.0 you had to switch it on. `-e PINEFORGE_BAR_MAGNIFIER=false` switches it off.
- `strategy.grossloss` and `strategy.avg_losing_trade` are positive numbers.
- `summary` in the report counts closed trades only. A position that is still open stays in the list `trades`.
- Periods of several days, such as `"3D"`, count from the year's first trading date. On a market whose hours name all seven days, every day counts from 1 January.
- Gold, crude oil and other markets with the hours `1800-1700`: the day and every bar count from 18:00, where trading starts. 1.16.0 counted from 17:00. If you want days from 17:00, write `1700-1700`.

**New**

- `market.json` takes the symbol's holidays, `"session_holidays": [20260101, 20260403]`, and days with other hours, `"session_corrections": [[20261127, "0930-1300"]]`. When a listed holiday has bars of its own, as on US index futures on Memorial Day, its first bar opens the next trading day.

Every change stands in the change logs of the [engine](https://github.com/pineforge-4pass/pineforge-engine/blob/main/CHANGELOG.md) and of the [converter](https://github.com/pineforge-4pass/pineforge-codegen-oss/blob/main/CHANGELOG.md).

## Why this repo exists

The engine (the C++ runtime) and the transpiler (`pineforge-codegen`) are
separate products. This repo is the single place they are composed. On the 0.x
line they have **independent version lineages**: it pins each one independently
and owns its **own semver**. From 1.0.0 on they **share one version**: the only
supported pair is engine `vX.Y.Z` with codegen `X.Y.Z`, prerelease included. The
release version is that pair version, or a later patch of it when only the
optimizer is newer (see [Pairing](#pairing-and-prereleases)).
Downstream consumers — the MCP servers, the app and end users — depend on this
combined image, never on the bare engine.

No upstream version is pinned in source. CI resolves them at release time and
records the pair in the **release tag message** (`engine=` / `codegen=`, read
back by `publish.yml`) and the image labels below; `docker/Dockerfile` takes them
as build-args with no defaults.

| Version | Where | Meaning |
|---------|-------|---------|
| `ENGINE_VERSION` | resolved by CI; recorded in the release tag message + `io.pineforge.engine.version` label | `pineforge-engine` release whose static-lib tarball (libpineforge.a + headers) is fetched |
| `CODEGEN_VERSION` | resolved by CI; recorded in the release tag message + `io.pineforge.codegen.version` label | `pineforge-codegen` PyPI version baked in |
| `VERSION` | repo root | 0.x: this image's own semver; from 1.0.0 on: the pair version, or a later patch of it with a newer optimizer |

The combined image also carries `io.pineforge.engine.version` /
`io.pineforge.codegen.version` labels and the
`PINEFORGE_ENGINE_VERSION` / `PINEFORGE_CODEGEN_VERSION` / `PINEFORGE_RELEASE_VERSION`
env vars so consumers can read exactly what is inside (`PINEFORGE_RELEASE_VERSION`
is the release tag, with its `v`: `v1.0.0`).

## Automated release flow

```
{engine, codegen, HPO} releases → existing producer events → handle-upstream.yml
  → lockstep VERSION + tag push (App) → automatic dispatch on main with tag input
  → publish.yml: guard tag shape, existence and ancestry → build verified SHA
  → release-finalize.yml: packages + facts (stable: measured release facts; prerelease: validated main snapshot) + immutable manifest
  → release-pair (compute validates; no deployment or receipt) / pineforge-release → consumer PR → own CI + E2E → merge/deploy → served receipt
  → release-receipts.yml → neutral aggregate status and owner issue
```

- `handle-upstream.yml` — receives `repository_dispatch` from engine / codegen-oss / HPO
  (`{version, prerelease, run_id}`), applies the pairing rule, sets `VERSION`,
  commits + pushes the tag (idempotent, with half-failed-release recovery and a
  downgrade guard). It then starts `publish.yml` itself, unless it recovers an older release.
- `publish.yml` — only by dispatch on `main` with a required `tag` input:
  first checks the release tag's shape, existence and reachability from main.
  It checks out the verified commit SHA, checks the pair, waits for upstream
  artifacts, builds a multi-arch candidate and verifies both child
  digests. `release-finalize.yml` binds package identities and facts (stable: measured release facts;
  prerelease: validated main snapshot) before publishing the immutable manifest, fixed/moving tags and
  `pineforge-release` with the [release-ready/v1 payload](docs/release-chain.md).
  It supports offline, hosted, application, web, data and license roles; only
  explicitly upgraded receivers are enabled. Private targets are configured in the
  protected `release-automation` environment, not published in the workflow or
  this diagram; each consumer gets an App token scoped to its configured target.
  A prerelease is skipped by policy for the application. Stable consumers without verified completion stay pending.
- `release-reconcile.yml` validates and repairs missed stable producer events;
  `release-receipts.yml` validates consumer evidence and repairs dropped callbacks.

The handler starts publication itself. For a failed start, an older release or a replay, a user with write access runs:
`gh workflow run publish.yml --repo pineforge-4pass/pineforge-release --ref main -f tag=<vX.Y.Z or vX.Y.Z-rc.N>`.
The first `tag-guard` job requires a main-ref dispatch, validates the complete
release tag pattern, fetches tags and main with full history, and requires the
tag to peel to a commit reachable from `origin/main`. A missing, malformed,
non-commit or side-branch tag fails before tagged checkout or publication.
Later tagged checkouts use its verified SHA with no persisted credentials.
Pushing a tag alone does not start publication.

The release, facts-automation and PR-CI jobs use GitHub-hosted runners.
The `authz` jobs use `runs-on: ubuntu-24.04`; the other jobs use
`runs-on: ubuntu-latest`, including candidate preparation, receipt planning and failure reporting, with these CI runner assignments: `python-test.yml` jobs `changes`, `fingerprint-canonical`, `description-renderer`, `release-ready-replay` and `release-ready` use `runs-on: ubuntu-24.04` for every configured event, including pushes to `main` and `master`. `facts-validate.yml` job `validate` uses `runs-on: ubuntu-24.04` for pull requests and pushes to `main`.
Those other jobs use `ubuntu-latest` as a standing exception for this repository.
The [release runner policy](docs/release-chain.md#release-runner-isolation) lists
the jobs (except `release-attempt-cleanup`, `report-compute-configuration-error` and `redeliver`) and the class boundary.

The rules live in `scripts/release_pair.py` (unit-tested in `tests/`).
`tools/release-dry-run/` replays the current handler and readiness graph offline,
including all three-component arrival orders, duplicate/lost delivery, missing
prerequisites and negative controls. Run in CI or on the approved cloud host,
never on a laptop:

```
python3 -m unittest discover -s tests -p 'test_release_*.py'   # the release rules
python3 tools/release-dry-run/dry_run.py --ready               # see its README for dependencies
```

### Before any release tag: candidate source-set gate

Run this before tagging an HPO release or this repository. It is a hard gate:
if any step fails, nothing is tagged until the cause is fixed. `publish.yml`
runs the same `locate` and `check` after the tag; this gate finds a missing
source set while no tag exists yet.

1. Build the candidate image for both architectures as `publish.yml` builds
   it: `docker/Dockerfile`, the same build arguments and pins (the HPO
   toolchain arguments come from
   `python3 scripts/release_sources.py toolchain-args docker/hpo-toolchain.args`),
   `linux/amd64` natively and `linux/arm64` under QEMU (the "Inspect release"
   and "Inspect hpo" steps).
2. Read each image's Debian package inventory, as the "Read Debian package
   inventories" step does:

   ```
   docker run --rm --platform linux/<arch> --entrypoint dpkg-query <image> \
     -W -f='${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n' > debian-<arch>.tsv
   ```

3. Locate the registered source set:

   ```
   python3 scripts/release_sources.py locate --registry docker/SOURCE-SETS.tsv \
     --amd64 debian-amd64.tsv --arm64 debian-arm64.tsv
   ```

   It fails when the amd64 and arm64 source pairs differ, when their set is
   not in `docker/SOURCE-SETS.tsv`, or when the registered pair count differs.
   Mirror the new Debian sources and register the set before tagging.
4. Check the mirror against the source set's release assets and its
   `SOURCES.list` asset, as the "Read Debian source release assets" and
   "Check Debian source mirror" steps do:

   ```
   python3 scripts/release_sources.py check --registry docker/SOURCE-SETS.tsv \
     --amd64 debian-amd64.tsv --arm64 debian-arm64.tsv \
     --release-assets source-assets.json --sources-list <list asset>
   ```

5. For a tag of this repository, confirm that npm serves the codegen browser
   package at the codegen version the candidate pins; the release stays a
   draft until it does, because finalize reads it from the registry:

   ```
   npm view @pineforge/codegen-pyodide@<codegen version> version
   ```

   If it is missing, dispatch codegen `publish-pyodide.yml` for that tag (a
   dry run, then `dry_run=false`) and wait until the command above prints the
   version.

Tag only when steps 3, 4 and 5 pass.

## Pairing and prereleases

- **0.x** — an upstream event moves its own component's pin; the other stays at
  the last release, and `VERSION` gets a patch bump. The 0.x line is stable-only.
- **From 1.0.0 on** — engine and codegen must be the same `X.Y.Z`, prerelease
  included, and `VERSION` becomes that pair version. Upstreams dispatch after
  their artifacts are published, so in either order the first event of a pair
  waits (its run logs the pending pin and builds nothing) and the partner's
  event finds the first one's artifacts (engine tarballs, codegen on PyPI) and
  completes the pair. It fails naming both versions when the partner has
  released a different new version (the pair can never form), when a tag records
  a mismatched pair, and when a 0.x event arrives after a 1.0 pair has landed.
  A probe that cannot reach GitHub or PyPI fails the run instead of waiting; re-run
  it. If a pair's tag push failed after its release commit reached `main`, the next
  event for that pair tags that commit. If both upstreams released but the hub only
  shows the first event's wait (the partner's dispatch was lost), re-run that
  waiting run: it probes again and completes the pair.
- **The optimizer** (`pineforge-hpo`) is part of the image from 1.6.0 on, and
  `VERSION` is its version. In a full release that is the pair's, and an event
  waits for all three. The optimizer and the image can also go further alone, as a
  later patch of the same `X.Y`: 2.0.1 with engine and codegen 2.0.0. The two
  submodules in the optimizer's tagged source name the pair it was tested with;
  if they aren't the tags of a released pair, the event fails and says so. The next
  engine and codegen then need a number above the last release.
- **Prereleases** (`X.Y.Z-rc.N`; PyPI spells the codegen
  `X.Y.ZrcN`) are published as a GitHub prerelease that is
  never Latest, with `prerelease: true` downstream.
- `client_payload.force: true` lets a 0.x event move its component backwards. On
  the 1.0 line neither the release nor its pair goes back, even forced: roll back
  by re-pointing image tags.

Credentials are a single org GitHub App (`PINEFORGE_APP_ID` /
`PINEFORGE_APP_PRIVATE_KEY`); no personal access tokens.
Operators may trigger events manually with their own gh login; no personal token is stored in this repository.

The automatic release chain's candidate/readiness gates, immutable event
contract, consumer completion adapter and supervisor setup are documented in
[docs/release-chain.md](docs/release-chain.md). Releases fan out only after the
combined image, package identities and facts (stable: measured release facts; prerelease: validated main snapshot) are ready.

## Image tags

`X.Y.Z` · `X.Y` · `latest` · `engine<E>-codegen<C>` · `sha-<short>`

`latest` and `X.Y` move, and only to the newest stable release. Every other name
stays on its image for good. So an image with an optimizer newer than its engine
and codegen has `engine<E>-codegen<C>-hpo<H>` in place of `engine<E>-codegen<C>`,
which stays with the image that had it first. A prerelease (for example
`1.0.0-rc.1`) gets `X.Y.Z-rc.N` · `engine<E>-codegen<C>` · `sha-<short>` only.

## Offline runtime and TLS

From 1.10.0 on the image uses Debian 13 (trixie), with the glibc 2.41 family and GCC 14.
This runtime floor supplies `__isoc23_strtol`, required by the immutable amd64
engine library; bookworm's glibc 2.36 cannot load that library.
The engine asset triples remain `linux-x86_64` and `linux-aarch64`.

The image is offline by design. The [backtest entrypoint](docker/entrypoint.sh)
transpiles and compiles locally using bundled code and mounted inputs, with no
runtime network fetch. The [release smoke](scripts/release_smoke.py) runs the
image with `--network=none`.

The runtime image carries no system CA bundle
(`/etc/ssl/certs/ca-certificates.crt`). The [Dockerfile](docker/Dockerfile) installs
`ca-certificates` only in build stages and does not copy their certificates into
the runtime. Outbound requests cannot reach remote services under `--network=none`.
Even with networking enabled, TLS clients that rely on the system CA store
cannot verify server certificates without supplied trust roots.

Adding `ca-certificates` for TLS inside the container requires a later image
pair, its own source set registered in `docker/SOURCE-SETS.tsv`, and a renewed
base-digest proof.

## Debian source packages

Every release carries or links the exact source packages for the Debian
packages installed in its image, including prereleases. The notice at
`/usr/share/doc/pineforge/SOURCES.txt` points to the image's release page,
whose notes link to the checked source bundle and its `set-NN.SOURCES.list`.
The `io.pineforge.sources.notice` and `io.pineforge.sources.url` image labels
identify the notice and release page. A local build with `RELEASE_VERSION=unknown`
uses the general releases page in its notice and adds a local-build line.

Licence terms for the repository are in [License](#license); the HPO image's bundled
components and their licence files are listed in
[HPO command and bundled licences](#hpo-command-and-bundled-licences).

A release's source assets are never deleted while its image remains on ghcr.

Before any image is pushed, the publish job builds the selected target locally
for both architectures, reads their Debian inventories, and requires equal
source/version sets. `scripts/release_sources.py` checks that the set is
registered in `docker/SOURCE-SETS.tsv`, the downloaded list matches its registered
SHA-256, every listed asset has the recorded size and SHA-256 on the holding
release, and the list covers exactly the image's source/version pairs. A failure
stops both image publishing and release creation for every `v*` tag.

The registry has five tab-separated columns: `set-id`, `release-tag`, `n-pairs`,
`sources-list-sha256`, and `list-asset` (the exact `set-NN.SOURCES.list` name).
The set id hashes sorted unique `source<TAB>version` lines with a final newline.
The separate box run fetches the real sources; the owner attaches them to a
holding release. Add registry rows only after those real list
files and their source assets are available. The registry records the 11 EN-150
source sets, set-12 to set-16 and the earliest release holding each bundle.
A new source set (an image package set not yet in docker/SOURCE-SETS.tsv) needs
its bundle attached to an earlier or dedicated release before its first publish,
because the guard looks up the holding release by tag before the new tag's
GitHub Release exists.

Set-17 mirrors the trixie image's 72 source/version pairs at `v1.4.0` with `set-17.SOURCES.list` (set-id `76b31d334dc701427d36bbd034b463bdd69101b3bb34e67aa9569bd892d6994a`).
The trixie image's new source set was derived from both native image inventories.
Those inventories established equal amd64/arm64 source/version sets. Every exact
source archive was mirrored, with a verified published list and asset mirror
before adding the registry row. The published 1.10.0 image passed `publish.yml`'s
source coverage checks and runtime smoke on both architectures.
Set-19 mirrors 72 source/version pairs at `v1.4.0` with `set-19.SOURCES.list`
(set-id `25857d474e649bb731a4e830ba9103644130832d573fae221adca87cadebe9c8`).
Set-20 mirrors 72 source/version pairs at `v1.4.0` with `set-20.SOURCES.list`
(set-id `8932a268ceda3a75586c758b40a742b91c78d488d5276383105d20499ec8e672`).
Set-21 mirrors 72 source/version pairs at `v1.4.0` with `set-21.SOURCES.list`
(set-id `c7406b891d3bc0a676d6ddb042931c6d444beaf9e919f382e581060a9a814ae4`).
Set-22 mirrors 72 source/version pairs at `v1.4.0` with `set-22.SOURCES.list`
(set-id `515ff97c38230d1d83788df56bfbe1bb8fb2b9f39c09b155bacb1533b39610c9`).
Set-23 mirrors 72 source/version pairs at `v1.4.0` with `set-23.SOURCES.list`
(set-id `7804f4edf6217bd58a002fe0916a95741ac1e83f419d3d7eb5df3abc7e88ee21`).
Set-24 mirrors 72 source/version pairs at `v1.4.0` with `set-24.SOURCES.list`
(set-id `4d5b43c50aa2009fcc41f5fe191161ad0b041c69df20da3e25e69c195a1396c5`).
The six toolchain pins map to `gcc-defaults` 1.220, `gcc-14` 14.2.0-19,
`binutils` 2.44-3, `eigen3` 3.4.0-5, `cmake` 3.31.6-2 and `make-dfsg` 4.4.1-2.
CMake and make remain build-only; the final inventories determine the complete
runtime source set, including glibc and all other base and dependency packages.

## License

The files in this repository (Dockerfile, entrypoint, scripts, workflows, tests)
are Apache-2.0: see [LICENSE](LICENSE). The image bundles software under its own
terms, so that licence does not cover the whole image:

- **`pineforge-engine`** (`libpineforge.a` and headers): Apache-2.0, with Eigen
  under MPL-2.0 — see the engine's
  [`LEGAL.md`](https://github.com/pineforge-4pass/pineforge-engine/blob/main/LEGAL.md).
- **`pineforge-codegen`** (the transpiler): source-available. From codegen
  1.3.0 (images from 1.3.0 on) it is under the PineForge Source License 1.2;
  earlier releases keep the licence they shipped with: codegen 1.2.0 (the
  1.2.0 image) the PineForge Source License 1.1, and codegen 1.0.0 to 1.1.0
  (images 1.0.0 to 1.1.0) the PolyForm Noncommercial License 1.0.0 with a
  Personal Trading exception. Personal trading is free; investment management
  (from 1.2 of the licence this includes trading a funded-trader challenge,
  evaluation or simulated account), use by or for a company or fund,
  embedding in a product and hosted or public-facing services need a
  commercial licence — see its
  [`LICENSE`](https://github.com/pineforge-4pass/pineforge-codegen-oss/blob/main/LICENSE)
  and [`LEGAL.md`](https://github.com/pineforge-4pass/pineforge-codegen-oss/blob/main/LEGAL.md).
- **Debian base image, g++, Eigen and Python**: their upstream licences.

The image's `org.opencontainers.image.licenses` label names the licences of the
PineForge components: `Apache-2.0 AND LicenseRef-PineForge-Source-License-1.2`
from 1.3.0 on, Apache-2.0 for the engine and this repository's files, and a
`LicenseRef` for the transpiler's LICENSE, the PineForge Source License 1.2 (no
SPDX identifier exists for it). The base image's packages, Eigen included, keep
the upstream licences listed above. The 1.2.0 image carries
`Apache-2.0 AND LicenseRef-PineForge-Source-License-1.1`, images 1.0.1 to 1.1.0
carry
`Apache-2.0 AND LicenseRef-PolyForm-Noncommercial-1.0.0-Personal-Trading`
(the transpiler's earlier LICENSE, the PolyForm Noncommercial License 1.0.0 as
modified by its Personal Trading and Commercial Use sections), and the 1.0.0
image carries `Apache-2.0`; the label does not name the codegen licence that 1.0.0 also carries.

## Harness / engine ABI

`scripts/sync-harness.sh <engine-version>` vendors exactly eighteen engine runtime
harness files into `docker/` from the pinned `pineforge-engine` tag, in sorted order:

- `bind_compiled_inventory.py`
- `entrypoint.sh`
- `pf_bars.py`
- `pf_sink.py`
- `pineforge_report_deadlines.py`
- `pineforge_report_supervise.py`
- `pineforge_result_file.py`
- `pineforge_sink_finalize.py`
- `pineforge_sink_to_json.py`
- `quota_columns.py`
- `request_feed_inventory.py`
- `run_execution_observer.py`
- `run_failure_codes.json`
- `run_json.py`
- `run_phase_transport.py`
- `run_quota.py`
- `selected_window_plan.py`
- `selected_window_report.py`

`handle-upstream.yml` syncs those files and regenerates `docker/HARNESS-SHA256SUMS`
for the engine version it releases. The Dockerfile requires the same eighteen names
and checks their installed bytes against the sums. It also refuses to build
when `docker/run_json.py`'s `EXPECTED_PF_ABI` differs from
`PF_ABI_VERSION` in the bundled engine headers.

The image includes the sink-to-JSON converter beside `pf_sink.py`. Invoke the
module with Python; `/opt/pineforge/bin` is not added to `PATH`, so no command
wrappers are installed. Use a retained, completed sink and its captured stdout
metadata, with a positive `--max-bytes` bound large enough for the sink:

```bash
docker run --rm --network=none \
  --mount type=bind,src="$PWD",dst=/in,readonly \
  --entrypoint python3 <image> \
  -I -B -S /opt/pineforge/bin/pineforge_sink_to_json.py \
  --in /in/report.pfsink --stdout-json /in/stdout.json \
  --out - --max-bytes 67108864 > report.json
```

Accept `report.json` only when the command exits zero.

On a build host, test a built image with the frozen engine vectors:

```bash
PINEFORGE_SINK_TEST_IMAGE=<image> \
  python3 -m unittest discover -s tests -p 'test_release_sink_image.py' -v
```

The test compares converter stdout byte for byte with the engine's committed
`valid.expected.to-json.json` and checks a captured C++ writer vector against
its recorded equity and trade rows. The fixture provenance is documented in
[`tests/fixtures/sink-vectors/README.md`](tests/fixtures/sink-vectors/README.md).

## HPO command and bundled licences

`docker build` without `--target`, using `docker/Dockerfile`, builds the
backtest image: the last `default` stage aliases the runtime, `release`.
The 1.10.0 packaging refresh moves every Debian-based stage to trixie and replaces
bookworm's GCC 12 pins with GCC 14; the checked harness and entrypoint stay unchanged.
`ENGINE_VERSION`, `CODEGEN_VERSION` and `GUARD_POLICY_SETS_SHA256` are required for that build, and its
entrypoint remains `/opt/pineforge/bin/entrypoint.sh`. The guard policy value is read from `docker/GUARD-POLICY-SETS.pin`, computed privately and never re-derived here; the image records it in the `io.pineforge.guard.policy-sets-sha256` label and in `/opt/pineforge/guard-policy.sha256`.

Use `--target hpo` to build the FULL image with the HPO command. It requires
`ENGINE_VERSION`, `CODEGEN_VERSION`, `GUARD_POLICY_SETS_SHA256`, `HPO_VERSION`, `HPO_WHEEL_SHA256`,
`HPO_SDIST_SHA256` and all six toolchain arguments listed below. That image accepts `docker run <image> hpo <subcommand>` for
`space-info`, `compile`, `run`, `walk-forward`, `study` and `warm-encode`. For example, inspect each
command's inputs with `docker run --rm <image> hpo compile --help`. The HPO
command has the C++ compiler, Eigen, engine headers and static library needed
to compile Pine-source studies, and a built `pineforge-hpo-native` runner.
`PINEFORGE_ENGINE_ROOT` and `PINEFORGE_HPO_NATIVE` point to those installed files.
The artifact cache is writable by the image's existing user; use `--cache-dir`
with a writable mount to retain compiled artifacts between containers.

With no first argument `hpo`, the dispatcher passes every argument unchanged
to the engine's existing `/opt/pineforge/bin/entrypoint.sh`. The eighteen engine
harness files and their byte and ABI checks remain in place.

For `--target hpo`, `HPO_VERSION` is a required build argument with no default,
recorded in the `io.pineforge.hpo.version` label and `PINEFORGE_HPO_VERSION`.
The build fetches
that release's wheel and native source, checks the wheel against the required
`HPO_WHEEL_SHA256`, and asks pip to resolve the wheel's `transpile`
extra against the already installed codegen. A resolution error or any planned
codegen replacement fails the build. The wheel is then installed separately
without dependencies under `/opt/pineforge/hpo`, beside codegen on `PYTHONPATH`.
Publishing validates both bound artifact digests before passing
`HPO_WHEEL_SHA256` and `HPO_SDIST_SHA256` to every HPO build, and the Dockerfile
refuses by name a build that lacks either. The native source
is checked against the sdist digest before extraction and compilation. These
per-release artifact pins come from verified producer bindings (argument mappings in `scripts/release_sources.py`), separate
from the six Debian toolchain versions below.

The box must supply exact Debian package versions through these required
build arguments; no toolchain version has been guessed:

| Build argument | Packages |
|---|---|
| `HPO_GCC_DEFAULTS_VERSION` | `gcc`, `g++`, `cpp` |
| `HPO_GCC_VERSION` | `gcc-14`, `g++-14`, `cpp-14`, `libgcc-14-dev`, `libstdc++-14-dev`, `libgcc-s1`, `libstdc++6` |
| `HPO_BINUTILS_VERSION` | `binutils` |
| `HPO_EIGEN_VERSION` | `libeigen3-dev` |
| `HPO_CMAKE_VERSION` | `cmake` (native build only) |
| `HPO_MAKE_VERSION` | `make` (native build only) |

`docker/hpo-toolchain.args` records those six pins as plain `NAME=VALUE` lines,
with comments and blank lines allowed, and no shell syntax. The trixie values
come from public Debian metadata for both amd64 and arm64. Both native image
builds completed, and `publish.yml` verified the published image's runtime on
amd64 and arm64. The publish parser rejects empty values; the historical test helper
discloses an empty value as an unfilled skip, which is never proof. Publishing
passes all six arguments to `--target hpo`; the default target does not need them.

The installed wheels' own `*.dist-info/licenses/` files are also copied to
`/opt/pineforge/licenses/pineforge-hpo/` (`LICENSE`, `NOTICE` and
`THIRD_PARTY_LICENSES/sobol_joe_kuo.txt`) and
`/opt/pineforge/licenses/pineforge-codegen/` (`LICENSE` and `NOTICE`). Both
images hold the engine's own `LICENSE` and `NOTICE`, from its release archive, in
`/opt/pineforge/licenses/pineforge-engine/`. The native source's
dlib and CORE-MATH licences sit in HPO's `THIRD_PARTY_LICENSES/` as `dlib.txt`
and `core_math.txt`. The runtime compiler packages, binutils and Eigen retain
their package copyright files at `/opt/pineforge/licenses/<package>/copyright`,
copied from `/usr/share/doc/<package>/copyright` before documentation cleanup.
`docker/LICENSE-SHA256SUMS` records every copied file; the build rejects missing
entries, remaining box-run placeholders or any `sha256sum -c` difference.

Source code for GPL-licensed components. The release image includes software
from Debian GNU/Linux 13 (trixie), among it the GNU C/C++ compiler (gcc/g++
14.2.0) and GNU binutils 2.44. Each package is distributed under its own
licence, recorded in the image at `/usr/share/doc/<package>/copyright`. For
every release, the complete corresponding source code of every Debian package in
the image, at the exact version installed, is published at no charge as release
assets of this repository. Each release's notes link its SOURCES.list, which
names every source package, its version and its SHA-256, and the release that
holds those source files. The publish workflow checks that this source set is
published before it builds and pushes an image. These source assets stay
available for at least three years after the last release that ships them. The
same packages can also be obtained from https://snapshot.debian.org/ under the
listed names and versions. To ask for the sources in another way, open an issue
in this repository.

The box runs `tests/test_release_hpo_image.py` (the CI test job discovers `test_release_*.py`). Its resolution check needs
`PINEFORGE_HPO_REJECTED_WHEEL` (the real 0.13.2 wheel) and
`PINEFORGE_HPO_ACCEPTED_WHEEL` (the real 0.15.0 wheel), each a file path or HTTPS
URL. With neither supplied it skips with an explicit fixture message; with
only one supplied it fails. `PINEFORGE_CODEGEN_WHEEL` can supply the real 1.5.0
wheel for an offline run; otherwise the test fetches it from PyPI and verifies
PyPI's digest. The same build helper must reject 0.13.2 because its real
`pineforge-codegen<1.4,>=1.1.0` bound excludes 1.5.0, then resolve 0.15.0 without
changing codegen. The tests also compute each target's stage dependencies,
compare `release` with the historical runtime digest, allowing the exact trixie
base change, and check dispatcher
argv and exit status, the unchanged harness check, a forced licence mutation
and the pinned README pair-rule bytes. The args-file tests
compare its names with the real Dockerfile's toolchain declarations and
required guards, reject malformed or duplicate entries, and report empty
values as a named `unfilled toolchain versions` skip until the box fills them.
