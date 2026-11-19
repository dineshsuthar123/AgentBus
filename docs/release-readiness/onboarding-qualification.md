# Documentation and onboarding qualification

Review branch `feature/studio-onboarding-20261120`, based on release-hardening
candidate `a6bf56ea14fe8343c5c9a3d0824161bfea0bb5bf`. The new work is for private
review. External pilot and production use remain blocked by the release gates.
The earlier candidate’s CI and review evidence applies to that candidate.

## Installer and observed milestone

Built and installed `syndra-0.6.0b1-py3-none-any.whl[ide]` in a fresh Windows
Python 3.12 virtual environment from a staged wheelhouse. Pip ran with
`--isolated --no-index` and package-index checks disabled. Wheel SHA-256
`3d422fb33ae3f543498d0f5bb777ea55c1dc3e198960f292ad4bf79bbeb4343d`.

The wheel’s supported `syndra studio` command starts the local daemon. The
onboarding route records the **first successful launch** after Studio redeems
the browser exchange and loads its authenticated control-plane snapshot. The
opt-in and invitation must then be present before the receiver registers the
event. The milestone applies to a Python installation directory per OS user.

## Observed results

| Scenario | Result |
| --- | --- |
| Windows wheel installed with cached dependencies | Fresh install succeeded without package-index access. The compiled Studio UI loaded from the installed wheel. |
| Linux wheel installed with cached dependencies | Ubuntu on WSL and Python 3.14 installed the same wheel with `--no-index`. Version, setup dry run and write, offline doctor, and the calculator fixture passed. The queue directory and database modes were `0700` and `0600`. |
| Skip, relaunch, and unattended setup | Keyboard skip persisted across reload. A launch without browser redemption produced zero registrations. |
| Browser preview, download, and invalid install | The static test observed zero backend or external requests. Edge downloaded the exact local wheel bytes. Pip rejected a corrupt wheel while a sandbox invitation was available. Both produced zero registrations. |
| Offline opt-in and reconnect | The browser showed a local queue and remained usable. Studio restarted under the same installation, submitted one registration, and showed that the sandbox provider had accepted both messages. The catcher stored one founder and one user message. |
| Duplicate submissions and concurrent retries | Twelve concurrent replays created the same two jobs. Changed contact details did not replace the initial consent. Restart and retry did not duplicate delivery. |
| Partial delivery and lost response | The founder message was accepted once. Only the user job retried after a transient failure and then a lost acceptance response. The catcher observed two unique messages, and the original retry keys were reused. |
| First run | Installed CLI `quickstart --json` returned `ok`, `verifier_passed`, and `reviewer_approved` as true and `network_used` as false. Both expected Python files were reported. Installed Studio created the guided workspace, ran the calculator task, and reached the Checks view. |
| Browser and accessibility | Edge ran desktop and 390px mobile scenarios with reduced motion, keyboard interaction, native field validation, and focus handoff. The public showcase passed 15 axe checks across distinct UI states with no rule violations. The installed mobile form had zero axe findings in the tested ruleset. |
| CLI guides | Windows version, deterministic doctor, workspace setup dry run and write, configuration paths, upgrade check, and migration status were exercised. Doctor reported a workspace error before the repository was initialized and succeeded after initialization. |
| Package update and removal commands | The offline `pip install --upgrade` invocation with the same version and `pip uninstall syndra` worked in a separate disposable Windows environment. |

The focused Python control and onboarding run passed 52 tests. The additional
installed-wheel checks for real download, corrupt installation, and guided
Studio execution passed in a 3-test onboarding run. Studio unit tests passed
203 tests across 48 files. Studio build and lint passed.

Original evidence is local under `.tmp/onboarding-review/`. The
`evidence/installed-browser.json` file contains the key assertions. The same
directory contains installed Studio screenshots and the fictional founder and
user HTML and text emails. Static preview coverage and screenshots are under
`.tmp/public-showcase-evidence/`.

## Remaining qualification

Email was exercised against a loopback mail catcher implementing the provider
contract. Live Resend delivery and inbox receipt remain unverified. Production
requires the verified sending domain, restricted provider credentials, the
founder address, the guide and support URLs, an HTTPS receiver with a private
durable data directory, and a private invitation per approved installation.
See the [operator configuration](../product/first-launch-onboarding.md#production-settings).

The browser review used the local static preview and the Windows wheel. The
macOS commands are source guidance. No native installer or separate versioned
upgrade artifact was available in this qualification. Full exact-commit CI
and eligible independent approval are still required for external rollout.
