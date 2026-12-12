# Evidence Gate

Evidence Gate checks a Solana market claim before an agent releases it. Give it a specific pool and a proposed claim. It checks what the data supports and emits an attributed statement or withholds the answer.

In the recorded example, CoinGecko returned **+94,374.293%** in the `h24` field of a **10-hour, 43-minute-old** UOF/SOL pool. The claim that this pool had risen by that amount since exactly 24 hours earlier was blocked. The timestamped claim about CoinGecko's field was allowed. [Powered by Coingecko API](https://www.coingecko.com/en/api)

## Run the recorded example

Use Python 3.10 or newer. The CLI uses the Python standard library.

```sh
python evidence_gate.py replay
python evidence_gate.py replay --json
python evidence_gate.py replay --recorded-agent
```

Replay runs the gate against [the captured pool and OHLCV summary](recordings/uof-sol.json). It runs offline without a key or an Ollama installation. The default replay uses deterministic actions. The recorded-agent option replays [the actions chosen by Gemma 3](recordings/agent-decisions.json), which inspected the history and withheld its answer.

| Draft from the replay CLI | Pool history shown | Recorded model actions | Statement allowed by the gate |
| --- | --- | --- | --- |
| ![CLI draft based on the h24 field](media/01-claim.png) | ![CLI evidence showing the pool age and oldest candle](media/02-evidence.png) | ![CLI showing the recorded model's decision to withhold](media/03-model.png) | ![CLI releasing the attributed field value](media/04-release.png) |

[Watch the 54-second demo](media/evidence-gate-demo.mp4). It shows the CLI's actual output for both replays.

## Live mode

Set the `COINGECKO_API_KEY` environment variable with a CoinGecko Pro API key from a plan that covers the on-chain endpoints. See [the variable name and blank value](.env.example). On Windows, the CLI also checks `%USERPROFILE%\coingecko-longtail.env` for the named entry when the variable is empty. Local environment files are ignored by Git.

```sh
python evidence_gate.py live --pool BJ998BdwvxqyEj5NdF6xhPV3P9TChCjn3YsSpHxmSnDy
python evidence_gate.py live --pool BJ998BdwvxqyEj5NdF6xhPV3P9TChCjn3YsSpHxmSnDy --kind reported-h24 --percent 10 --json
```

The second command tests a proposed field value of 10%. Live data can change after the bundled capture. If the pool or a source is unavailable, the CLI reports the failure and withholds unsupported statements.

## Local model

With Ollama serving an installed local `gemma3:4b`, run:

```sh
python evidence_gate.py agent --model gemma3:4b
python evidence_gate.py agent --model gemma3:4b --pool BJ998BdwvxqyEj5NdF6xhPV3P9TChCjn3YsSpHxmSnDy
```

The model sees the claim type, timestamps, reported value, and the current verdict. It can request pool history, ask the gate to evaluate an attributed field quote, or withhold. The Python gate validates every proposed release. A model failure withholds the statement.

| Claim | Evidence the gate requires |
| --- | --- |
| `reported-h24` | The same pool, observation time, and percentage in the CoinGecko response. |
| `rolling-24h` | Exact comparison prices for the same pool. A pool created after the baseline is blocked. Candle-only evidence for older pools leads to abstention. |
| `candle-24h` | Two completed, nonempty USD candle closes 24 hours apart. The result names the two candle close times. |

`--percent` sets the proposed number. Without it, the field and rolling options evaluate the observed `h24`, and the candle option computes a return when both closes are available. A corrected statement can be released after an initial block. The JSON includes the original verdict, tool decisions, last check, and released statement. The exit code is 0 when a statement is released and 2 when it is withheld.

## How Coingecko API is used

The project finds the pool's base and quote mints, creation timestamp, and `price_change_percentage.h24` using the [pool detail endpoint](https://docs.coingecko.com/reference/pool-address). It uses the [pool OHLCV endpoint](https://docs.coingecko.com/reference/pool-ohlcv-contract-address) for USD candles on the same pool and mint. Missing intervals remain missing. In live mode the history query is bounded by the pool observation time. The Analyst key goes in the official HTTPS request header.

## How Solana is used

The research is specific to a Solana DEX pool and its base and quote mint addresses. Live mode also uses Solana mainnet [getAccountInfo](https://solana.com/docs/rpc/http/getaccountinfo) with finalized commitment to verify the base mint's token program and account type. This check is timestamped independently and keeps its own slot. The bundled market snapshot has no independent RPC reading.

## Verify

```sh
python -m unittest discover -s tests -v
```

The tests cover source binding, missing data, mismatched values, candle comparisons, and credential isolation.
