# Terminal framework check: Bubble Tea 2.4.1

**Verdict (2026-12-22): pass.** Bubble Tea 2.4.1 draws its first complete frame
without waiting for a terminal that never answers queries.

On a silent pseudo-terminal the first frame took about 20 ms, and 26.6 ms in the
worst of 300 runs. The limit was 200 ms. The runs covered 120x40, 80x24 and
32x24, each with 24-bit color and with `NO_COLOR`, on Linux arm64 with Go 1.27.5.
The test has not run on macOS.

## Limits to plan for

- Exit can take 0.5 seconds on a silent terminal when the program quits within
  one second of sending a query. When replies arrived just as the program quit,
  a few exits took up to 1 second.
- If the program quits at once and replies take longer than 500 ms, they can
  reach the shell as typed text.
- Bubble Tea reads `NO_COLOR` as a boolean and ignores a value such as `yes`.
  Pass `NO_COLOR=1` to it when the variable has any value.

## Run the check

With Go 1.26 or later, from this directory:

    go test -v ./...

Direct dependencies, with their maintainers and licenses, are listed in `go.mod`.
