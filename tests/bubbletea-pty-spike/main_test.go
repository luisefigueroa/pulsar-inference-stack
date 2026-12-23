package main

import (
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/charmbracelet/x/term"
	"github.com/creack/pty"
)

const (
	firstFrameLimit = 200 * time.Millisecond
	blockTime       = time.Second
	hangLimit       = 10 * time.Second
	sentinel        = "end-of-input"
)

var (
	runs   = flag.Int("runs", 5, "runs of each case")
	binary string

	sizes = []pty.Winsize{{Cols: 120, Rows: 40}, {Cols: 80, Rows: 24}, {Cols: 32, Rows: 24}}

	// answers holds each query that the program sends and a terminal's reply.
	answers = map[string]string{
		"\x1b[?2026$p": "\x1b[?2026;2$y",                   // synchronized output
		"\x1b[?2027$p": "\x1b[?2027;2$y",                   // Unicode width
		"\x1b]11;?\a":  "\x1b]11;rgb:1010/2020/3030\x1b\\", // background color
		"\x1b[6n":      "\x1b[5;7R",                        // cursor position
		"\x1b[>q":      "\x1bP>|test 1.0\x1b\\",            // terminal version
		"\x1b[c":       "\x1b[?62;22c",                     // device attributes
		"\x1b[?u":      "\x1b[?0u",                         // keyboard mode
	}
	queryPattern = func() *regexp.Regexp {
		var all []string
		for query := range answers {
			all = append(all, regexp.QuoteMeta(query))
		}
		return regexp.MustCompile(strings.Join(all, "|"))
	}()

	// allReplies is what the program reports when every query is answered.
	// Bubble Tea has no message for the device attributes reply.
	allReplies = []string{"background", "cursor", "keyboard", "mode 2026", "mode 2027", "version"}

	stylePattern = regexp.MustCompile("\x1b\\[([0-9;:]*)m")
	// paletteOSC matches the sequences that set the terminal's own colors.
	paletteOSC = regexp.MustCompile("\x1b\\](?:4|10|11|12);[^?]")
)

func TestMain(m *testing.M) {
	flag.Parse()
	dir, err := os.MkdirTemp("", "bubbletea-pty-spike-")
	if err != nil {
		panic(err)
	}
	binary = filepath.Join(dir, "spike")
	build := exec.Command("go", "build", "-o", binary, ".")
	build.Stderr = os.Stderr
	code := 1
	if err := build.Run(); err == nil {
		code = m.Run()
	}
	os.RemoveAll(dir)
	os.Exit(code)
}

// terminal is the far end of a pseudo-terminal. It reads all output. With
// answer set it also replies to queries, in order and after delay, as a real
// terminal does; otherwise it stays silent.
type terminal struct {
	near, far *os.File
	answer    bool
	delay     time.Duration

	input chan typed // what the terminal sends to the program, in order

	mu       sync.Mutex
	output   []byte
	answered int // offset after the last query handled
	queries  []string
	rows     int
	frame    chan time.Time // receives the time of the first complete frame
}

type typed struct {
	text string
	at   time.Time
}

func openTerminal(t *testing.T, size pty.Winsize, answer bool, delay time.Duration) *terminal {
	t.Helper()
	far, near, err := pty.Open()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { near.Close(); far.Close() })
	if err := pty.Setsize(near, &size); err != nil {
		t.Fatal(err)
	}
	term := &terminal{near: near, far: far, answer: answer, delay: delay,
		rows: int(size.Rows), frame: make(chan time.Time, 1), input: make(chan typed, 64)}
	go term.write()
	go term.read()
	return term
}

func (t *terminal) write() {
	for next := range t.input {
		time.Sleep(time.Until(next.at))
		io.WriteString(t.far, next.text)
	}
}

func (t *terminal) read() {
	chunk := make([]byte, 64<<10)
	seen := false
	for {
		n, err := t.far.Read(chunk)
		now := time.Now()
		if err != nil {
			return
		}
		t.mu.Lock()
		t.output = append(t.output, chunk[:n]...)
		for _, at := range queryPattern.FindAllIndex(t.output[t.answered:], -1) {
			query := string(t.output[t.answered+at[0] : t.answered+at[1]])
			t.queries = append(t.queries, query)
			if t.answer {
				t.input <- typed{answers[query], now.Add(t.delay)}
			}
		}
		if all := queryPattern.FindAllIndex(t.output[t.answered:], -1); len(all) > 0 {
			t.answered += all[len(all)-1][1]
		}
		if !seen && completeFrame(t.output, t.rows) {
			seen = true
			t.frame <- now
		}
		t.mu.Unlock()
	}
}

// completeFrame reports whether output holds both markers of every row.
func completeFrame(output []byte, rows int) bool {
	// Bubble Tea turns automatic wrapping off to draw the bottom right cell,
	// which splits the last marker.
	output = bytes.ReplaceAll(output, []byte("\x1b[?7l"), nil)
	for row := 1; row <= rows; row++ {
		if !bytes.Contains(output, fmt.Appendf(nil, "r%02d", row)) ||
			!bytes.Contains(output, fmt.Appendf(nil, "e%02d", row)) {
			return false
		}
	}
	return true
}

// snapshot returns copies of the output and the queries so far.
func (t *terminal) snapshot() (string, []string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	return string(t.output), slices.Clone(t.queries)
}

// unread returns the input that is still queued for the next program.
func (t *terminal) unread(tb testing.TB) string {
	tb.Helper()
	if _, err := term.MakeRaw(t.near.Fd()); err != nil {
		tb.Fatal(err)
	}
	if _, err := io.WriteString(t.far, sentinel); err != nil {
		tb.Fatal(err)
	}
	var queued []byte
	chunk := make([]byte, 4096)
	for !bytes.HasSuffix(queued, []byte(sentinel)) {
		n, err := t.near.Read(chunk)
		if err != nil {
			tb.Fatal(err)
		}
		queued = append(queued, chunk[:n]...)
	}
	return strings.TrimSuffix(string(queued), sentinel)
}

type result struct {
	firstFrame time.Duration // from just before the process start
	exit       time.Duration // from the "q" key to the process end
	output     string        // everything the terminal received
	afterExit  string        // the part received after the process ended
	unread     string        // input left for the next program
	queries    []string
	report     report
}

type options struct {
	size   pty.Winsize
	env    []string
	answer bool
	delay  time.Duration // of each reply
	idle   time.Duration // between the first frame and "q"
	args   []string
}

func run(t *testing.T, o options) result {
	t.Helper()
	screen := openTerminal(t, o.size, o.answer, o.delay)
	before, err := term.GetState(screen.near.Fd())
	if err != nil {
		t.Fatal(err)
	}

	var stderr bytes.Buffer
	cmd := exec.Command(binary, o.args...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = screen.near, screen.near, &stderr
	// A fixed environment: SSH_TTY or TERM_PROGRAM would change the queries.
	cmd.Env = append([]string{"TERM=xterm-256color", "COLORTERM=truecolor", "PATH=" + os.Getenv("PATH")}, o.env...)
	start := time.Now()
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	hang := time.AfterFunc(hangLimit, func() { cmd.Process.Kill() })
	defer hang.Stop()

	var res result
	select {
	case at := <-screen.frame:
		res.firstFrame = at.Sub(start)
	case err := <-done:
		output, _ := screen.snapshot()
		t.Fatalf("no complete frame: %v\nstderr: %s\noutput: %q", err, stderr.String(), output)
	}

	time.Sleep(o.idle)
	quit := time.Now()
	if o.delay == 0 {
		screen.input <- typed{"q", quit} // after the replies so far
	} else if _, err := io.WriteString(screen.far, "q"); err != nil { // ahead of them
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatalf("exit: %v\nstderr: %s", err, stderr.String())
	}
	res.exit = time.Since(quit)

	after, err := term.GetState(screen.near.Fd())
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(before, after) {
		t.Error("the terminal mode was not restored")
	}

	// Let the last output and any late reply arrive. The terminal echoes input
	// again now, so a late reply would also show on the screen.
	time.Sleep(50*time.Millisecond + o.delay)
	res.output, res.queries = screen.snapshot()
	res.unread = screen.unread(t)
	if end := strings.LastIndex(res.output, "\x1b[?1049l"); end < 0 {
		t.Error("the alternate screen was not left")
	} else {
		res.afterExit = res.output[end:]
	}
	if err := json.Unmarshal(stderr.Bytes(), &res.report); err != nil {
		t.Fatalf("report: %v\nstderr: %s", err, stderr.String())
	}
	slices.Sort(res.report.Replies)
	return res
}

// colors returns the parameters of each style sequence that sets a color.
func colors(output string) []string {
	var found []string
	for _, match := range stylePattern.FindAllStringSubmatch(output, -1) {
		for _, field := range strings.Split(match[1], ";") {
			code, _ := strconv.Atoi(strings.Split(field, ":")[0])
			if code >= 30 && code <= 49 || code == 58 || code >= 90 && code <= 107 {
				found = append(found, match[1])
				break
			}
		}
	}
	return append(found, paletteOSC.FindAllString(output, -1)...)
}

func checkClean(t *testing.T, res result) {
	t.Helper()
	if !slices.Equal(res.report.Keys, []string{"q"}) {
		t.Errorf("the program received the keys %q, want only q", res.report.Keys)
	}
	if res.unread != "" {
		t.Errorf("input left for the next program: %q", res.unread)
	}
	// An echoed reply shows the escape byte as "^[".
	if strings.Contains(res.afterExit, "^[") {
		t.Errorf("escape text on the screen after exit: %q", res.afterExit)
	}
}

func summary(times []time.Duration) string {
	slices.Sort(times)
	round := func(d time.Duration) time.Duration { return d.Round(100 * time.Microsecond) }
	return fmt.Sprintf("median %v, worst %v", round(times[len(times)/2]), round(times[len(times)-1]))
}

// TestFirstFrame is the acceptance check: no wait on a terminal that never
// answers. The answering terminal is the control for the same measurement.
func TestFirstFrame(t *testing.T) {
	for _, terminal := range []struct {
		name    string
		answer  bool
		replies []string
	}{{"silent", false, []string{}}, {"answering", true, allReplies}} {
		for _, size := range sizes {
			for _, color := range []struct {
				name string
				env  []string
			}{{"24-bit", nil}, {"NO_COLOR", []string{"NO_COLOR=1"}}} {
				name := fmt.Sprintf("%s/%dx%d/%s", terminal.name, size.Cols, size.Rows, color.name)
				t.Run(name, func(t *testing.T) {
					var frames, exits []time.Duration
					for range *runs {
						res := run(t, options{size: size, env: color.env, answer: terminal.answer})
						frames, exits = append(frames, res.firstFrame), append(exits, res.exit)
						if res.firstFrame >= firstFrameLimit {
							t.Errorf("first complete frame after %v, limit %v", res.firstFrame, firstFrameLimit)
						}
						if want := fmt.Sprintf("size %dx%d", size.Cols, size.Rows); !strings.Contains(res.output, want) {
							t.Errorf("the frame does not say %q", want)
						}
						// Without this, a program that asks nothing would pass.
						for query := range answers {
							if !slices.Contains(res.queries, query) {
								t.Errorf("the program did not send the query %q", query)
							}
						}
						if !slices.Equal(res.report.Replies, terminal.replies) {
							t.Errorf("the program received the replies %q, want %q", res.report.Replies, terminal.replies)
						}
						checkClean(t, res)

						used := colors(res.output)
						if color.env == nil {
							if !strings.Contains(strings.Join(used, " "), "38;2;40;180;90") {
								t.Errorf("no 24-bit color in %q", used)
							}
						} else if len(used) > 0 {
							t.Errorf("color sequences with NO_COLOR: %q", used)
						}
					}
					t.Logf("first frame: %s; exit: %s; %d runs", summary(frames), summary(exits), *runs)
				})
			}
		}
	}
}

// TestDetectsStall proves that the measurement would show a stall. The program
// holds its screen back until the background color arrives.
func TestDetectsStall(t *testing.T) {
	args := []string{"-block", blockTime.String()}
	silent := run(t, options{size: sizes[1], args: args})
	answering := run(t, options{size: sizes[1], args: args, answer: true})
	t.Logf("first frame: silent %v, answering %v", silent.firstFrame, answering.firstFrame)
	if silent.firstFrame < blockTime {
		t.Errorf("silent terminal: first frame after %v, want at least %v", silent.firstFrame, blockTime)
	}
	if answering.firstFrame >= firstFrameLimit {
		t.Errorf("answering terminal: first frame after %v, limit %v", answering.firstFrame, firstFrameLimit)
	}
}

// TestDetectsUnreadReply proves that the check for leftover input works.
func TestDetectsUnreadReply(t *testing.T) {
	screen := openTerminal(t, sizes[1], false, 0)
	const reply = "\x1b[?62;22c"
	if _, err := io.WriteString(screen.far, reply); err != nil {
		t.Fatal(err)
	}
	time.Sleep(50 * time.Millisecond)
	if output, _ := screen.snapshot(); !strings.Contains(output, "^[") {
		t.Errorf("the echoed reply is not in the output %q", output)
	}
	if got := screen.unread(t); got != reply {
		t.Errorf("unread input %q, want %q", got, reply)
	}
}

// TestLateReplies quits while the replies are still on their way.
func TestLateReplies(t *testing.T) {
	res := run(t, options{size: sizes[1], answer: true, delay: 150 * time.Millisecond})
	t.Logf("first frame: %v; exit: %v", res.firstFrame, res.exit)
	if res.firstFrame >= 150*time.Millisecond {
		t.Errorf("first frame after %v, so the replies were not late", res.firstFrame)
	}
	checkClean(t, res)
}

// TestExit measures the wait at exit on a silent terminal. Bubble Tea waits
// up to 500 ms for replies if it sent a query within the last second.
func TestExit(t *testing.T) {
	soon := run(t, options{size: sizes[1]})
	later := run(t, options{size: sizes[1], idle: 1200 * time.Millisecond})
	t.Logf("exit: %v right after the first frame, %v after 1.2 s", soon.exit, later.exit)
	if soon.exit >= time.Second {
		t.Errorf("exit right after the first frame took %v", soon.exit)
	}
	if later.exit >= firstFrameLimit {
		t.Errorf("exit after 1.2 s took %v", later.exit)
	}
	checkClean(t, soon)
	checkClean(t, later)
}

// TestNoColorValue checks a NO_COLOR value that is not a boolean.
func TestNoColorValue(t *testing.T) {
	res := run(t, options{size: sizes[1], env: []string{"NO_COLOR=yes"}})
	if used := colors(res.output); len(used) > 0 {
		t.Errorf("color sequences with NO_COLOR=yes: %q", used)
	}
}
