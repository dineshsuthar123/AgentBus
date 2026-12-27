# Terminal evaluation contract

The development host is the Windows x64 Ryzen 7 8845HS (16 logical processors, 16 GB installed), CPython 3.12, with Ubuntu on WSL2 for Linux checks. Run the installed candidate outside the checkout. Use pywinpty 3.1.2 on Windows, the standard PTY on Linux, and psutil for observation. Keep the machine free of concurrent build and load campaigns during measurement.

Before measurements, the engineering targets are initial command entry in 2 s cold and warm after installation, p95 key echo within 100 ms, under 2% of one CPU while idle for 10 s and less than 32 MiB resident growth during a 60 s burst. Use three launches and 30 key observations per trial. Measure 100 delivered events per second for a minute separately with a synthetic presentation driver, bounded to 80 visible rows. Require lossless ordering within the retained window, explicit gap notification, page retrieval within 200 ms and authenticated snapshot recovery within 5 s on healthy loopback. A synthetic driver measures presentation only. Report unmeasured metrics separately. Retain failed trials and label competing activity, first-run setup and terminal driver limitations. These targets are engineering observations, with no service uptime commitment.

Run `python scripts/terminal_probe.py --output PATH` with the installed interpreter and test dependencies. The PTY test drives a real terminal session including bracketed paste, resize, detach and linear output. Install pytest in the test environment and run `python -I scripts/terminal_recovery.py --output PATH` with the installed local wheel. This creates a disposable deterministic task and measures three disconnects, each followed by same-session authentication and a complete snapshot request. It does not simulate a daemon restart. Use `python -I scripts/terminal_pressure.py --output PATH` separately for the synthetic presentation workload. Use a new output file for each attempt.

Repeat manually in Windows Terminal and a Linux terminal. Inspect focus after Alt+Tab, OS clipboard paste, wide and combining glyphs, Ctrl+C, Ctrl+Q, normal shell restoration and return from an ordinary human shell. Verify another process and any detached run survive. Test Narrator on Windows and Orca on Linux with linear mode. Confirm context, exact actions, errors and recovery can be read without color, timing or a pointer. Record terminal, assistive software version, observer, input method, result and unresolved barriers. Automated transcript matches cannot approve accessibility.

## Version 2 measurements

Keep the original probe and observations at PR 43. For paired runs install psutil, pyte 0.8.2 and on Windows pywinpty 3.1.2 into both wheel environments. Use the same CPython minor and dependency versions. Run `python -I scripts/terminal_probe.py --sample first --output first.json` once per new environment, followed by two fresh processes with `--sample warm` and distinct outputs. Alternate baseline and candidate, then reverse the order for the next pair. Use `--sample plain` for linear mode. Keep AC, terminal dimensions and load stable. New installations do not establish a cold machine cache. Record all attempts including driver errors. Report range and dispersion. Use a separate `-X importtime` process for import diagnostics.

The old raw marker remains a comparator. Driver setup and process creation are separate. The new clock starts immediately before spawn. A rendered command input followed by a successful about response establishes command entry. Authentication requires both the connected header and the authenticated loopback response after trust. Resizing and Unicode bracketed paste are checked against the rendered field. Echo checks wait for new data and compare the entire growing token. Retain the original two-second objective and report every milestone.

Run `python -I scripts/terminal_traffic.py --output loopback.json` for authenticated traffic, separate from the presentation-only synthetic driver. It holds a real task read response during cooperative cancellation. It then commits ten numbered fixture events every 100 ms for a minute through the disposable state store. Inspect actual production times, memory, cursor order, backlog age, retained window, refresh timings, cancellation and effects separately. A successful driver exit does not certify all latency targets.

## Independent operator session

Use a new local profile and a disposable committed repository. Record OS, terminal, input method, reader and versions, observer, wheel hash, date and barriers for each case. Perform the walkthrough in [terminal](terminal.md) by keyboard, first in screen mode and then with `--plain` using Narrator or Orca. Check spoken context and exact review, Escape without execution, focus after switching applications, real clipboard paste, composer, task progress, approval refusal, diff, verifier and replayability. Start a slow disposable task, close the owner, attach from a new terminal or trust after retirement, resolve any interrupted request and check final effects. Verify Ctrl+C and Ctrl+Q restore the parent terminal and leave unrelated work alone. Retain the observations under the [assessment contract](qualification/assessment.md). An unavailable reader or observer leaves this gate blocked.


### Linux PTY resize verification

The probe starts the client in a separate session without a controlling terminal.
After updating the PTY dimensions with TIOCSWINSZ it sends SIGWINCH directly
to that child. Version 2 reports with this correction identify the method in
`resize_delivery`. Verify the size notification with
`python -m pytest tests/test_terminal_resize.py` on Linux. Preserve any original
pre-correction failures separately. The rendered command field still has to
match the entire input after resize and bracketed paste.
