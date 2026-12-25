# llm-bench

[![CI](https://github.com/juusolatva/llm-bench/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/juusolatva/llm-bench/actions/workflows/ci.yml)
[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=juusolatva_llm-bench&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=juusolatva_llm-bench)
[![CodeScene Average Code Health](https://codescene.io/projects/88707/status-badges/average-code-health)](https://codescene.io/projects/88707)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=juusolatva_llm-bench&metric=coverage)](https://sonarcloud.io/summary/overall?id=juusolatva_llm-bench)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Python](https://img.shields.io/badge/python-3.13%20%7C%203.14-blue)](https://www.python.org/downloads/)

A benchmark for checking how well LLMs write and fix code. It sends 36 small programming and terminal tasks to every model on one or more OpenAI-compatible servers, extracts the code from each reply, and builds and tests it against a hidden harness inside a sandbox. When a solution fails, the build/test output is sent back so the model can try again.

It works with any server that implements `GET /v1/models` and `POST /v1/chat/completions`, including Ollama, LM Studio, the llama.cpp server, vLLM and hosted OpenAI-compatible APIs (see [Hosted APIs](#hosted-apis)).

## Tasks

There are 4 tasks per language: 3 "write this" tasks of increasing difficulty and 1 "fix this code" task.

| Language | Tasks |
|---|---|
| Python | `py_parse_duration`, `py_fix_top_customers`, `py_deep_merge`, `py_retry_decorator` |
| C | `c_join_path`, `c_parse_kv`, `c_fix_intvec`, `c_eval_expr` (built with ASan + UBSan) |
| C++ | `cpp_top_words`, `cpp_lru_cache`, `cpp_fix_buffer`, `cpp_interval_set` (built with ASan + UBSan) |
| Rust | `rust_version`, `rust_csv_line`, `rust_fix_inventory`, `rust_topo_order` (built with `-O` and overflow checks) |
| Go | `go_word_freq`, `go_kv_http`, `go_fix_count_lengths`, `go_parallel_map` (run with `-race`) |
| TypeScript | `ts_parse_config`, `ts_map_limit`, `ts_fix_route`, `ts_broadcaster` (checked with `tsc --strict`) |
| x86-64 assembly | `asm_sum_above`, `asm_parse_u64`, `asm_fix_memmove`, `asm_stable_sort` (GNU as, called from C) |
| Bash | `bash_top_words`, `bash_rotate_backups`, `bash_fix_rename`, `bash_access_log` |
| Terminal | `term_find_refs`, `term_set_port`, `term_fix_portable`, `term_compare_dirs` |

Bash tasks ask for reusable scripts: arguments, usage errors, exit codes and the Bash language itself. Terminal tasks ask for the one-off commands you would type to search, edit and compare files with everyday tools (grep, sed, awk, find, sort, comm, xargs), including fixing commands written for macOS so they work with the GNU tools. They run with no arguments in a prepared directory with tricky file names (spaces, quotes, leading dashes, hidden files) and allow no other interpreters. The harnesses enforce that rule with stubs for the installed interpreters (`python*`, `perl*`, `node`, ...) placed first on `PATH`, which catches ordinary use, not the sandbox: a solution that deliberately calls an interpreter by its absolute path or compiles a helper program isn't stopped.

The tests check only what the prompt states. Run `./llm_bench.py --list-tasks` to list them.

Each task is a directory under [`tasks/`](tasks):

```
tasks/<lang>/<task>/
  prompt.md          # sent to the model as is
  test_solution.py   # hidden test harness (test.c, test.cpp, test.rs, solution_test.go, test.ts or test.sh for other languages; test.c for assembly)
  reference/
    solution.py      # a known-correct solution (not sent to the model), named like the model's solution file
```

The task name is the language prefix plus the directory name, so `tasks/python/parse_duration` is `py_parse_duration`.

A solution passes when its harness exits with status 0 and has printed its final line, `harness: all checks passed`, after its last check (Rust harnesses use libtest's `test result: ok.` summary instead). So a solution that ends the process early with status 0, for example with `sys.exit(0)` at import, fails instead of skipping the remaining checks. Rust solutions are built as a library crate and the harness as a separate test crate, so the functions and types a prompt asks for must be `pub`. TypeScript solutions are compiled together with the harness by `tsc --strict`, so a type error in either file fails the build, and the harness imports the names the prompt asks for (`import { route } from "./solution.js";`), which must be exported.

### Private tasks

Tasks published on the internet can end up in model training data. To benchmark with tasks of your own, create a directory with the same layout and pass it with `--tasks-dir`. It replaces the built-in tasks; to run both, also pass the built-in directory:

```sh
./llm_bench.py localhost:11434 --tasks-dir ~/my-tasks
./llm_bench.py localhost:11434 --tasks-dir ~/my-tasks --tasks-dir ./tasks
```

Their harnesses must print the final line too (Rust harnesses import the solution's items from the `solution` crate: `use solution::parse_csv_line;`, TypeScript harnesses from `./solution.js`). A harness that ends with a plain `ok`, as before benchmark version 0.5.0, fails every solution.

## Requirements

- Linux with cgroup v2 and a user systemd manager (`systemd-run --user` must work). This is the default on current Fedora, Ubuntu, Debian, Arch etc. desktop and server installs.
- [bubblewrap](https://github.com/containers/bubblewrap) 0.8 or newer (`bwrap`); 0.11 or newer for the Go tasks, which need its overlay support for their build cache (see [Go tasks](#go-tasks)). Fedora, Debian 13 and Ubuntu 26.04 ship 0.11 or newer; Debian 12 (0.8) and Ubuntu 24.04 (0.9) don't, so skip the Go tasks there with `--task`.
- Python 3.13+ (standard library only, nothing to `pip install`). Run the script from a clone of this repository so it finds `tasks/`.
- The toolchains for the languages you benchmark, on `PATH`: `python3`, `gcc`, `g++` (C++17), `rustc` (edition 2021), `go` (1.23+), `node` (22+) and `tsc` (TypeScript 5.5 to 6.x), `bash`, plus coreutils/findutils; GNU diffutils (`diff`, `cmp`), `grep`, `sed` and `gawk` for the terminal tasks; binutils `nm` (installed with `gcc`), `awk` and an x86-64 host for the assembly tasks. You only need the toolchains for the tasks you select with `--task`.

Example installs:

```sh
# Fedora
sudo dnf install bubblewrap gcc gcc-c++ libasan libubsan golang rust
# Debian / Ubuntu
sudo apt install bubblewrap build-essential golang rustc gawk
```

`rustc` installed via rustup also works: the sandbox exposes only the resolved toolchain directory, not `~/.cargo` or `~/.rustup`.

Node and TypeScript can come from a version manager such as fnm or nvm, or from a system-wide install: the benchmark uses the `node` and `tsc` that come first on `PATH` (for example after `npm install -g typescript@6` in the Node installation you use) and exposes only the Node binary and the `typescript` package directory to the sandbox, not the rest of a version manager's installation, its global packages or your home directory. A system-wide install under `/usr` is visible like the rest of `/usr`, which the sandbox mounts read-only for every language, global packages in `/usr/lib/node_modules` included. Wrappers that replace `tsc` with a script or binary of their own (Volta, asdf or pnpm shims) aren't supported, and neither is TypeScript 7, whose compiler is a native binary in separate per-platform packages that the sandbox doesn't mount. Tested with Node 24.22.1 and TypeScript 6.0.3; TypeScript results can differ between `tsc` versions, whose checks and error messages change.

## Usage

```sh
./llm_bench.py http://localhost:11434/v1            # Ollama
./llm_bench.py localhost:1234                       # LM Studio (http:// and /v1 are added)
./llm_bench.py a=host-a:11434 b=host-b:1234         # two servers, benchmarked in parallel
./llm_bench.py localhost:8080 -m 'qwen*' --task 'py_*' --task 'rust_*'
./llm_bench.py localhost:11434 --resume              # continue an interrupted run
./llm_bench.py localhost:11434 --repeat 3 --resume   # top up to 3 trials per task
./llm_bench.py --summary results_*.csv               # summary table of earlier runs
./llm_bench.py --summary results_*.csv --format markdown --per-task   # for a README or an issue
```

Endpoints are given as `[NAME=]URL`. `NAME` labels the endpoint in output files (default: `HOST_PORT`). If no endpoint is given on the command line, they are read from the space-separated `LLM_BENCH_ENDPOINTS` environment variable. HTTP redirects are never followed (a redirect would send the API key to another location), so give the final URL. URLs with credentials (`USER:PASSWORD@`) are refused, since they would appear in the log and the output files: give a key with `LLM_BENCH_API_KEY` or `--api-key` instead. Proxies set in the environment (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`) apply only to endpoints outside the local network: requests to `localhost`, loopback, private and link-local addresses, the shared address space `100.64.0.0/10` (carrier-grade NAT, and mesh VPNs such as Tailscale), names without a dot (`gpu-box`) and names ending in `.local`, `.lan`, `.internal`, `.home.arpa` or `.localhost` go directly.

| Option | Default | Description |
|---|---|---|
| `-m, --model PATTERN` | all | Only models whose ID matches an exact ID or shell glob. Repeatable. Without `-m`, embedding models and vision-language (`vl`) variants are skipped. An ID the server lists twice runs once, and IDs that aren't printable strings of at most 1000 characters are ignored. |
| `--task PATTERN` | all | Only tasks whose name matches a shell glob, e.g. `'py_*'`. Repeatable. |
| `--list-tasks` | | List tasks and exit. |
| `--tasks-dir DIR` | `tasks/` | Load tasks from `DIR` instead of the built-in ones. Repeatable. |
| `--api-key KEY` | | Bearer token sent to every endpoint. Prefer setting `LLM_BENCH_API_KEY` or `OPENAI_API_KEY` (read when `--api-key` isn't given): other users on the machine can see command-line arguments in the process list. A warning names each endpoint the key would reach over plain `http://` outside the local network. |
| `--timeout SEC` | 1800 | Per-request timeout, from connecting to the end of the reply (a server that keeps sending slowly can't stretch it). It must cover model load time plus generating `--max-tokens` tokens on your slowest model. |
| `--max-tokens N` | 23768 | Completion token limit. The prompt (up to ~9k tokens with feedback) plus `N` must fit in the model's context window: the default is the most that fits a 32k (32768-token) context with the default `--attempts`. |
| `--attempts N` | 3 | `1` = single shot; `N` = first attempt plus `N-1` retries with build/test feedback. |
| `--temperature T` | server default | Sampling temperature. Same as `--param temperature=T`. |
| `--param KEY=VALUE` | | Extra request parameter such as `top_p=0.9`, `seed=1` or `reasoning_effort=low`. `VALUE` is parsed as JSON when possible (numbers, `true`, lists), otherwise used as a string. Repeatable; giving the same `KEY` twice with different values is an error. |
| `--no-stream` | | Don't stream replies. By default task requests are streamed (`"stream": true` with `"stream_options": {"include_usage": true}`), so the benchmark can measure the time to the first token (`prompt_seconds`). Use this for a server that streams without reporting token usage, since such replies lose their token counts. A server that answers a streaming request with a plain reply works either way. It isn't part of the `settings` hash. |
| `--no-context-check` | | Skip the per-model context check (see below). |
| `--repeat K` | 1 | Run `K` rounds: `K` trials of every task per model. Results vary between trials (sampling), so several rounds show how much of a difference between models is noise. |
| `--resume` | | Skip trials that already have a finished row in the results file with the same settings and task version (`config`), e.g. after an interruption or to add `--repeat` rounds. Trials that failed on request errors (`http_*`, `bad_response`, `disconnected`, `wrong_model`, or `skipped` after request errors) or because the sandbox failed (`sandbox_error`) are run again; the summary then scores the new trial instead of the failed one. Trials skipped by `--max-length-finishes` are final. |
| `--max-length-finishes K` | never | Skip a model's remaining trials after `K` of them ended with a reply cut off at `--max-tokens`, so one model that rambles can't eat the whole run. |
| `--before-model CMD` | | Run `CMD` on this machine before each model is loaded and wait for it to finish, e.g. `lms unload --all --host gpu-box` (see "One model at a time" below). It's split like a shell command but runs without a shell (use `sh -c '...'` for `&&` or a `sleep`), outside the sandbox, with `LLM_BENCH_ENDPOINT`, `LLM_BENCH_URL` and `LLM_BENCH_MODEL` (the model about to load) in its environment. It runs in its own process group, which is killed when the command exits, times out (5 minutes) or is interrupted with Ctrl-C, so nothing it started keeps running (a server it starts must detach with `setsid`). A missing program, a non-zero exit status or a timeout stops that endpoint and logs the last 2000 bytes of the command's output; the trials it didn't run get no rows, so `--resume` runs them later. With several endpoints it runs for each endpoint's models while the others keep running, so it must act only on the server in `LLM_BENCH_URL`: a command with a fixed host would unload that host's model in the middle of its trials. It isn't part of the `settings` hash. |
| `--summary CSV...` | | Print the summary table of existing results files and exit. No endpoint needed. |
| `--format FORMAT` | `table` | With `--summary`: print the summary as a terminal `table`, `markdown` (a pipe table, notes as paragraphs below it) or `csv` (plain numbers, see below). |
| `--per-task` | | With `--summary`: also print a task × model table of passes per trial, to see which tasks separate the models. With `--format csv`, it's printed instead of the summary. |
| `-o, --output-dir DIR` | `.` | Where results and transcripts are written. |
| `-t, --tag TAG` | | Write `results_<endpoint>_<TAG>.csv`, so runs with different settings don't overwrite each other. The tag is also recorded in each row, and the summary keeps rows with different tags apart, so a tag can separate runs that differ in something the benchmark can't see (e.g. the server's runtime or KV cache settings). |

### Server setup tips

- **Context length.** With the defaults a retry request can need about 32k tokens of context (roughly 1k + 4k per retry + `--max-tokens`, 32768 exactly). That is an estimate for typical retries, and the context check below verifies only that much: a failing reply that isn't cut off can be up to `--max-tokens` long (reasoning is stripped before it goes back to the model), so a model whose long replies fail can still overflow a context that passed the check. Configure the server for at least 32k (32768 tokens). Many servers default to much less and silently truncate the prompt. For example, Ollama uses `OLLAMA_CONTEXT_LENGTH=32768`, and LM Studio sets the context length in the model's load settings. If you can't, lower `--max-tokens` or `--attempts` so the need fits.
- **Context check.** Before each model's first task, the benchmark loads it with a tiny request (its time goes into `load_seconds`, not the first task) and then checks the context: it measures the model's tokens per word with a short filler prompt, sends a filler prompt of the needed size, and compares the prompt tokens the server reports. A server that truncates reports too few; one that refuses answers with an error. Token counts that aren't plausible (not whole numbers, or under 0.5 or over 10 tokens per word) are never used to size the prompt: too few tokens per word means even the calibration prompt was cut off (`short`), and anything else leaves the context `unchecked`. The result is recorded in the `context` column and a failed check is repeated under the summary. It costs one long prompt per model; `--no-context-check` skips it. Since that prompt fills nearly the whole context and its reply is a single token, its time is almost all prompt processing: the benchmark records the prompt tokens per second as `pp_tok_per_s` (tokens the server reports as cached in `usage.prompt_tokens_details.cached_tokens` don't count). The prompt carries a fresh random marker after its fixed first line, so a server's prompt cache can't answer a repeat of it from an earlier run.
- **One model at a time.** Models are benchmarked one after another. If the server keeps earlier models loaded, the next model may not fit in VRAM and run partly on the CPU, which only affects timing. Let the server evict old models: Ollama with `OLLAMA_MAX_LOADED_MODELS=1`, LM Studio with the auto-evict option for JIT-loaded models. Even then, a model loaded right after another one can end up partly outside VRAM if the old model's memory isn't free yet when the new one loads (seen with LM Studio on Windows): it then runs several times slower than when it's loaded first, from its first task on. `--before-model` avoids this by unloading everything before each model, e.g. `--before-model 'lms unload --all --host gpu-box'` with LM Studio's `lms` CLI (it comes with the LM Studio app; without it, a short script can do the same through LM Studio's REST API, where `GET /api/v1/models` lists the loaded instances and `POST /api/v1/models/unload` unloads one), or `sh -c 'lms unload --all --host gpu-box && sleep 10'` to also wait for the memory to be released.
- **Thinking models.** `<think>…</think>` blocks are removed before code extraction, as is everything before a `</think>` without an opening tag (some chat templates put the opening tag in the prompt). `[THINK]…[/THINK]` counts the same. Tags inside a fenced code block are left alone, as part of the code. A reply that is only unfinished reasoning (an opening `<think>` that never closes, typically cut off at `--max-tokens`) counts as containing no code. Reasoning returned in a separate field (`reasoning_content` or `reasoning`) isn't scored either: it's saved in the transcript as `reasoning.md`, and its token count is recorded in `reasoning_tokens` when the server reports it. Reasoning tokens still count toward `--max-tokens`, so raise it if replies end with `finish_reason=length`.
- **Code extraction.** The system prompt asks for exactly one fenced code block. If a reply has several, the blocks tagged with the task's language (for example ` ```python ` or ` ```py `, or a file name with such an extension, ` ```solution.py `) are the candidates, or all blocks if none is tagged that way. The last candidate is used, which is the fix when a reply quotes the original code first, unless it is less than a third as long as the longest one (a usage example or a snippet after the full file); then the longest is used. A closing fence normally stands on its own line; one glued to the end of a code line (` x = 1``` `) closes the block only if no closing fence on its own line comes before the next opening fence, so a code line that ends in backticks doesn't cut the code short. A block whose opening fence is indented (inside a list item) loses that indentation from each line, as in CommonMark. Fences use backticks (`~~~` fences aren't recognized). A reply without a complete fenced block is used as is, or from after an opening fence that never closes if the reply starts with that fence or the fence has the task's language tag.

### Hosted APIs

Cloud models work like a local server when their provider offers an OpenAI-compatible API, as many providers and aggregators do. Give the provider's base URL with its path, a `NAME` for the output files, and the provider's API key in `LLM_BENCH_API_KEY`. For example, with the Gemini API (a key from Google AI Studio), or OpenRouter, which serves many providers' models with one key:

```sh
export LLM_BENCH_API_KEY=...   # the provider's API key
./llm_bench.py gemini=https://generativelanguage.googleapis.com/v1beta/openai -m 'gemini-*-flash'
./llm_bench.py openrouter=https://openrouter.ai/api/v1 -m 'anthropic/claude-*'
```

- **Choose models with `-m`.** Without it, every chat model the API lists is benchmarked, which can be hundreds on an aggregator.
- **One provider per run.** The API key goes to every endpoint in the run, so endpoints of different providers would each receive the other's key. Run them one after another: each endpoint writes its own results file.
- **Cost.** Every task costs up to `--attempts` requests per trial, plus the retries of rate-limited ones (below), and each model starts with a one-token warm-up and the context check, a prompt of about 32k tokens. Hosted models usually document a context well above that, so `--no-context-check` can save that prompt. Try a few tasks with `--task` first and check the token counts.
- **Rate limits.** A request refused with `HTTP 429`, including the one that lists the models, is sent again after the wait its `Retry-After` header asks for, or else after 5, 15, 30, 60 and 120 seconds. Like the waits for an unreachable server, they count toward `seconds` (and so `sec`, `s/pass` and `pass_sec`) but not toward `tok/s`. If the server asks for more than 300 seconds (usually a spent daily quota) or the request is still refused after the last wait, the endpoint is skipped (listing) or the trial gets `finish_reason=http_429`, and 3 request errors in a row skip the rest of the model's trials; `--resume` runs those trials again later.
- **What to compare.** Strong models may pass nearly every task, which leaves token use (`compl_tok`, `reason_tok`) and speed (`sec`, `s/pass`, `pass_sec`, `prompt_s`, `gen_tok/s` or `tok/s`) to tell them apart. Token counts are comparable with any other run. Times include the network and the provider's current load, so compare them between hosted runs made around the same time, use `--repeat` to see how much they vary, and don't compare them with local hardware. When the log shows rate-limit waits, `gen_tok/s` (or `tok/s`) is the fairer speed figure, since `sec`, `s/pass` and `pass_sec` include them. `load_seconds` is only the first request's latency.
- **API keys, not subscriptions.** The benchmark needs an API key (pay as you go or a free API tier). Chat subscriptions and coding-agent CLIs that sign in with an account don't provide an OpenAI-compatible API.

## Output

- `results_<endpoint>[_<tag>].csv`: one row per trial (one model working on one task, through all its attempts), written as each trial finishes, so an interrupted run keeps its results. Rows are **appended**, so re-running a few models adds to an existing file instead of replacing it. Re-running the same model and task under the same settings adds another trial of it (unless `--resume` finds it already done). Columns:

  | Column | Meaning |
  |---|---|
  | `run_id` | UTC start time of the run with milliseconds, e.g. `20261107T202918.123Z` (older versions wrote whole seconds). |
  | `endpoint`, `model`, `task`, `lang` | What was run. |
  | `tag` | The run's `--tag`, empty without one. |
  | `repeat` | Number of this trial of the task for this model and `config` (1, 2, …), continuing after the rows already in the file. |
  | `passed`, `passed_on`, `attempts` | 1 if any attempt passed; which attempt passed (0 = none); attempts made. |
  | `prompt_tokens`, `completion_tokens` | Token usage summed over all attempts, as reported by the server (counts that aren't non-negative integers are ignored). |
  | `reasoning_tokens` | The part of `completion_tokens` spent on reasoning, summed over all attempts (`usage.completion_tokens_details.reasoning_tokens`). Empty unless every reply reported it. |
  | `seconds` | Time spent waiting for replies (not building and testing). |
  | `usage_seconds` | Request time of the replies that reported their completion tokens (even 0), without waits for an unreachable server: the throughput's time base. Empty in rows from older versions. |
  | `prompt_seconds` | Time to the first token of the replies, summed over all attempts: mostly prompt processing, plus the network and any queueing. A retry's prompt starts with the previous one, so a server with a prompt cache only processes the new part. The first token is the first piece of text or reasoning (or the end of an empty reply). Empty unless every reply was streamed and reported its completion tokens, when a reply's usage reports reasoning tokens that the stream didn't carry (hidden reasoning: the first token comes only after it), and in rows from older versions. A server or proxy that holds back the stream and sends it all at once makes it about as long as the whole request. |
  | `load_seconds` | Time of the model's warm-up request, i.e. mostly load time. The same for all of a model's rows in a run. |
  | `pp_tok_per_s` | Prompt processing speed measured by the context check (see above), in prompt tokens per second. The same for all of a model's rows in a run. Empty when the check didn't pass or was skipped, and in rows from older versions. |
  | `finish_reason`, `fail_stage` | See below. |
  | `context` | Result of the context check: `ok`, `short:<tokens>` (truncated at about that many tokens), `rejected:<error>`, or `unchecked`. |
  | `params` | Request parameters set with `--param` / `--temperature`, as JSON. Anything not listed is the server's default. |
  | `settings` | Hash of the settings alone (benchmark version, system prompt, limits, parameters). The summary only averages rows with the same `settings`. |
  | `config` | Hash of everything that affects the result: benchmark version, system prompt, `--max-tokens`, `--attempts`, `--timeout`, parameters, sandbox limits, and the task's own prompt, harness and build commands. Rows with equal hashes were produced under the same conditions. |

  A file written by an older version whose columns are all still current is upgraded before a run appends to it: it's rewritten once with the current columns, and the new ones are empty in its existing rows, apart from `tag`, which gets the run's `--tag` (the file's name came from it). The benchmark refuses to append to a file with other columns (or the same column twice), and leaves a file it can't upgrade untouched.
- `runs/<endpoint>[_<tag>]/<model>/<task>/<config>/repeat_<r>/attempt_<n>/`: `response.md` (raw model reply), `reasoning.md` (the reasoning the server returned beside the reply in a separate field, if any; cut after 1,048,576 characters), `log.txt` (build/test output), and the files that were tested. `<config>` and `r` match the row's `config` and `repeat`, so later trials never overwrite earlier transcripts, even after settings or a task change. `<model>` is the model ID if it only contains letters, digits, `.`, `_` and `-` (and doesn't start with a dot). Otherwise those other characters (and a leading dot) are replaced by `_` and `~` plus a 16-digit hash of the ID is appended, so `org/model` becomes `org_model~<hash>`. The name doesn't depend on which other models are run, so two models practically never share a directory, not even across runs (that takes a collision of the 64-bit hashes; within a run, `-2`, `-3`, … are appended then). IDs longer than 200 bytes are cut to fit before the hash is added. `runs/` (and the output directory, if the run creates it) is created readable only by you, since transcripts hold the harnesses, which may come from a private `--tasks-dir`; directories that already exist keep their permissions.
- A summary table on stdout, one line per endpoint and model (when every model in the table has the same endpoint, it's named once above the table instead of in an `endpoint` column, and the notes and the `--per-task` table name models without it; rows with different tags are kept apart, with a `tag` column, `-` for rows without one, and the tag in parentheses after the model name (`model (tag)`) in the notes and the `--per-task` table): `pass@1` (tasks passed on the first attempt), `passed` (tasks passed within `--attempts`), per-language results, token counts (`reason_tok` only when some row reports reasoning tokens; `-` for a model unless every trial that got a reply reported them, since a partial count isn't on the same scale as `compl_tok`), total reply time (`sec`), reply time per passed task (`s/pass`: `sec` divided by `passed`, so time spent on failed trials counts too and a model can't look fast by passing only the quick tasks; `-` without passes), time per passing trial (`pass_sec`: only the passed trials' time divided by `passed`, so timeouts and replies cut off at `--max-tokens` don't inflate it; a trial that passed on a later attempt counts with all its attempts. Use it to compare the speed of models that pass nearly the same tasks, since a model that passes only the quick tasks also looks fast here; `-` without passes), throughput (`tok/s`: completion tokens per second of the replies that reported them, from `usage_seconds`; `-` without any, or when no tokens were generated; rows from older versions without `usage_seconds` count with all their reply time if they ended with a reply that reported token usage; it includes prompt processing, so it's lower than the pure generation speed) and load time. Streamed replies add `prompt_s` (time to the first token, summed over a round's tasks and attempts and averaged over rounds, part of `sec`; `-` for a model unless every trial that got a reply has `prompt_seconds`) and `gen_tok/s` (generation speed: completion tokens per second after the first token, from the trials with `prompt_seconds`). These columns appear only when some model has the numbers. When every model in the table has `gen_tok/s`, the table leaves out `tok/s`, since `prompt_s`, `compl_tok` and `gen_tok/s` already give it; it stays in the summary CSV. When only some models have `gen_tok/s` (e.g. a results file from an older version next to a new one), `tok/s` stays for every model, so all of them have a speed to compare. The context check's prompt processing speed (`pp_tok_per_s`) is only in the summary CSV: it comes from one synthetic prompt that fills nearly the whole context, so it's a model's worst case and can differ a lot from the prompt time of the tasks. Models are sorted by `passed`, then `pass@1`, then fewest `compl_tok`. With `--resume` the table covers the whole results file; otherwise just this run. Ctrl-C stops the run promptly and still prints the summary of the trials finished so far. Endpoint and model names longer than 60 characters are cut short (ending in `…`) in the table and its notes, characters that aren't printable are shown as escapes (`\x1b`), and `--format markdown` escapes Markdown markup in names, so they render as written.

  A **round** is one trial of every task. When tasks have several trials (`--repeat`, or re-runs under the same settings), scores are mean passes per round, shown as `mean±sd/tasks`, and a `rounds` column shows the number of trials per task. The ± is the standard deviation of a single round's score, estimated from each task's pass rate: if two models are closer than that, one round can't tell them apart. It needs at least two trials of every task, so a model with only one trial of some task (one round next to repeated models, or an interrupted `--repeat`) shows `mean/tasks` without it, with a note under the table. Tokens and seconds are then means per round, and `s/pass` and `pass_sec` divide one mean by the other. `--summary` works the same on any set of results files; rows are only averaged when their `settings` match (otherwise a `settings` column tells the groups apart). Models with the same settings are all scored on the same version of each task, its newest one (from the latest `run_id`): rows of older versions are left out, so a model without trials of a task's newest version is scored without that task. A row of a trial that ended in a request error or was skipped (the ones `--resume` runs again) is left out when a later run has a trial of the same task to take its place, as `--resume` does, with a note under the table; each later trial replaces one such row, the oldest first. Otherwise it counts as a failed round. Scores are only comparable between models scored on the same tasks; when models with the same settings were scored on different tasks (because of `--task`, or a task version that only some of them were run on), a warning under the table names the tasks each one is missing.

  `--summary --format csv` prints the same numbers unformatted, one record per endpoint, tag, model and settings: `endpoint`, `tag`, `model`, `settings`, `tasks`, `rounds_min`, `rounds_max`, `pass1`, `pass1_sd`, `passed`, `passed_sd` (the spreads are empty unless every task has at least two trials), per language `<lang>` (mean passes) and `<lang>_tasks`, then `prompt_tokens`, `completion_tokens`, `reasoning_tokens`, `seconds`, `prompt_seconds` (means per round), `seconds_per_pass`, `pass_seconds`, `tok_per_s`, `gen_tok_per_s`, `pp_tok_per_s` and `load_seconds`. Unknown values are empty, and notes go to stderr. Text cells that start with `=`, `+`, `-` or `@` get a leading `'`, so spreadsheets show them as text instead of running them as formulas (the results CSV keeps model IDs exactly as the server sent them). With `--per-task` the CSV has one record per model and task instead: `endpoint`, `tag`, `model`, `settings`, `task`, `lang`, `trials`, `passed`, `passed_on_first`.

`finish_reason` is the server's value for the last reply (`stop`, `length`, …) or one of these:

| Value | Meaning |
|---|---|
| `timeout` | No reply within `--timeout`. |
| `http_<code>` | The server returned an HTTP error, e.g. the model failed to load or crashed, or the prompt didn't fit its context, or a redirect (`http_3xx`), which isn't followed. |
| `bad_response` | The reply wasn't a valid chat completion (invalid or truncated JSON, no `choices`, a `finish_reason` that isn't a printable string of at most 100 characters, a body over 8 MiB, …), or a streamed reply was malformed: an error event, an event over 8 MiB, a stream over 64 MiB, or a stream without a finish reason (cut short). |
| `disconnected` | The connection dropped while the server itself stayed reachable (typically a crashed model process). |
| `oversized` | The reply text exceeded 1,048,576 characters. Nothing is written to disk for it. |
| `wrong_model` | The reply's `model` names another model the endpoint lists (other than a dated snapshot of the requested one, such as `gpt-4o-2024-08-06` for `gpt-4o`): some servers, LM Studio among them, answer a request for a model they no longer have, e.g. one deleted during the run, with whichever model is loaded. The model's remaining trials are skipped, and `--resume` runs them all again. Other names in `model`, such as a hosted API's own name for the model, aren't checked. An alias that the server resolves to another model it lists, such as a router like `openrouter/auto`, gets `wrong_model` too. |
| `skipped` | Not attempted: the model had 3 request errors (`http_*`, `bad_response`, `disconnected`) in a row or a `wrong_model` reply (`fail_stage` `request`), or reached `--max-length-finishes` (`fail_stage` `budget`), so its remaining trials were skipped. `--resume` runs the first kind again, not the second. |
| `sandbox_error` | The sandbox failed before the test script started, so none of the reply's code ran: for example `systemd-run` couldn't start the unit, or `bwrap` couldn't set up the namespaces. The model gets no feedback, the trial ends, and `--resume` runs it again. The benchmark then runs a trivial command in the sandbox. If that fails too, it stops the endpoint, and the trials it didn't get to have no rows. |

If the model's warm-up request fails (for example it can't be loaded), all its tasks get that request error as `finish_reason` with `fail_stage` `load`, and the next model runs.

If the server itself becomes unreachable, the benchmark retries the request after 10, 30 and 60 seconds, then stops that endpoint. Tasks it didn't get to have no rows.

`fail_stage` says where the last attempt failed: `build` (compiling), `test` (the test harness failed, or exited with status 0 without printing its final line), `time_limit` (building and testing exceeded the 60 s sandbox limit), `no_code` (the reply contained no code), `request` (one of the request-level failures above), `load` (the model failed to load), `budget` (skipped by `--max-length-finishes`) or `sandbox` (the sandbox failed before the test script started; `finish_reason` `sandbox_error`). It's empty when the task passed.

## Go tasks

`go test -race` needs a race-instrumented build of the Go standard library, which takes about 35 s to compile from scratch on a 2-CPU sandbox: over half of the 60 s limit. So when Go tasks are selected, the benchmark first compiles it once into a temporary build cache (about 1–2 minutes, running only trusted code). Each sandbox then sees that cache through an overlay whose writes go to a private tmpfs, so attempts can't change it for each other. This needs bubblewrap 0.11+ and overlayfs in user namespaces (Linux 5.11+). If warming the cache or the overlay fails, the benchmark exits before the first trial instead of letting every Go attempt compile from scratch, where correct solutions could hit the time limit; its message gives the `--task` options that skip the Go tasks.

The solution is built as a module with `go 1.22` in its `go.mod`, and the prompts say that newer language features and standard-library APIs (range-over-func iterators, `slices.Sorted`, `sync.WaitGroup.Go`) aren't allowed. The compiler rejects the newer language features; `go test` runs a fixed set of vet checks that includes `stdversion`, which rejects the newer APIs with every supported `go` (it joined the default set only in Go 1.27). The sandbox never downloads a toolchain (`GOTOOLCHAIN=local`), so at startup the benchmark checks that `go` is 1.23 or newer, the first whose vet has `stdversion`, and otherwise stops with the `--task` options that skip the Go tasks. The build cache warm-up also covers the vet results of the standard packages the tasks use. Tests run with `go test -timeout=40s`, so a solution that hangs or deadlocks fails with Go's own timeout report, which names the running test and shows where each goroutine is blocked, instead of being killed silently at the 60 s limit.

## TypeScript tasks

The solution and harness are compiled with a fixed `tsconfig.json` (`strict`, target ES2023, the ES2023 and DOM libraries, `"types": []`) and run with `node` as ES modules. There is no `@types/node`, so solutions can use the ECMAScript standard library and the web-standard globals Node also provides (`console`, `URL`, `setTimeout`, ...), but no Node modules or globals such as `process`; the prompts say so. `tsc` prints its errors with the offending source line, and the benchmark removes the color codes from that output before sending it back to the model. At startup the benchmark checks that `tsc` runs inside the sandbox, so a TypeScript install that needs files outside its own package stops the run instead of failing every solution.

## Assembly tasks

The assembly tasks ask for one function in `solution.s`, in GNU assembler syntax (AT&T, or Intel with `.intel_syntax noprefix`), that a C harness calls. They need an x86-64 Linux host: at startup the benchmark checks that `gcc` targets x86-64 and otherwise stops with the `--task` flags that skip them. The solution is assembled for baseline x86-64 (up to SSE2, plus `endbr64`), so newer instructions such as AVX or POPCNT fail the build and results don't depend on the CPU. A build step checks that the solution doesn't switch to another instruction set with `.arch`, references no outside symbol (no libc calls) and exports exactly one global symbol, the requested function.

The harness calls the function through a wrapper that puts sentinels in the callee-saved registers and junk in the others, and reports any System V ABI violation by name (a callee-saved register not preserved, a changed `%rsp`, the direction flag left set). ASan doesn't check hand-written assembly, so inputs sit next to inaccessible pages to catch reads and writes out of bounds. Each case runs in a child process with a time limit, so a crash or an infinite loop fails that case and the output still names it.

## Sandbox

Model-generated code never runs directly on the host. Each build and test runs inside:

- a **bubblewrap** sandbox with all namespaces unshared (no network), all capabilities dropped and a cleared environment. Only `/usr`, `/bin`, `/sbin`, `/lib*`, `/etc/alternatives` and `/etc/ld.so.cache` (so the system's symlinks and shared libraries resolve), the Rust toolchain, the Node binary, the TypeScript package and a read-only copy of the task's files are visible, and everything is written to private tmpfs mounts.
- a transient **systemd user unit** with a memory limit (2 GiB, no swap), a task limit (128), a CPU limit (200 %), a 60 s run time limit and a file-size limit. Before starting the sandbox, a small launcher checks that these cgroup limits were actually applied and refuses to run if not, naming the limit that is missing. Output beyond 1 MiB stops the unit at once, so a loop that prints fails right away instead of running into the time limit. A test that is still running 5 s before the time limit gets SIGABRT (SIGQUIT for Go) and 2 s to exit, so the feedback shows where it hung: Python's fault handler prints a traceback, the sanitizers a stack trace (C, C++, assembly), Go a goroutine dump, and Rust tests run one at a time so the output names the one still running. At the memory limit everything in the sandbox is killed at once, so the benchmark adds a note about the limit to the feedback.

If the sandbox is unavailable, the benchmark exits before contacting any server. There is no option to run without it.

## Development

```sh
uv run --locked --no-build --group dev ruff check .
uv run --locked --no-build --group dev ruff format --check .
uv run --locked --no-build --group dev pytest -rs
```

The end-to-end tests run scripted replies from a mock OpenAI-compatible server through the real sandbox. They and the reference-solution runs skip themselves where the sandbox isn't available (containers, CI), and the reference runs also skip languages whose toolchain is missing. Run the full suite on a Linux host with the sandbox requirements above before changing the runner, the sandbox or a task; the first Go reference run warms the Go build cache, which takes about a minute.

CI (GitHub Actions) runs the ruff linter and format check and pytest on Python 3.13 and 3.14, SonarQube Cloud analysis with test coverage, CodeQL (GitHub's default setup), and an OSV-Scanner scan of the repository's dependency lockfiles (currently just `uv.lock`).

To add a task, create its directory under `tasks/`, including a reference solution. No code changes are needed. `tests/test_reference.py` runs every reference solution through the sandbox and expects it to pass, which catches broken harnesses. See [AGENTS.md](AGENTS.md) for the conventions tasks follow.

## License

[MIT](LICENSE)
