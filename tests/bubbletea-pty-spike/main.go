// Command bubbletea-pty-spike draws one test screen with Bubble Tea.
//
// It is a feasibility check, not part of Pulsar: nothing in the repository
// calls it. main_test.go runs it on a pseudo-terminal that never answers
// terminal queries and measures the time to the first complete frame.
//
// From this directory, with Go 1.26 or later:
//
//	go test -v ./...
//	go test -v -run FirstFrame ./... -args -runs 50
//
// The screen fills the window. Each row starts with rNN and ends with eNN, so
// that a reader of the output can tell a complete frame from a partial one.
// "q" quits; the program then writes what it received to standard error as JSON.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
)

// report lists what reached the program through its input.
type report struct {
	Keys    []string // key presses and pasted text
	Replies []string // terminal replies, by kind
}

type stopWaiting struct{}

type model struct {
	width, height int
	// blocking holds the screen back until the background color arrives or
	// this time passes: the stall that the test must be able to detect.
	blocking time.Duration
	got      *report
}

// Init sends the queries that a full client could send at startup. Bubble Tea
// adds its own for synchronized output, Unicode width and the keyboard mode.
func (m model) Init() tea.Cmd {
	cmds := []tea.Cmd{
		tea.RequestBackgroundColor,
		tea.RequestCursorPosition,
		tea.RequestTerminalVersion,
		tea.Raw("\x1b[c"), // primary device attributes
	}
	if m.blocking > 0 {
		cmds = append(cmds, tea.Tick(m.blocking, func(time.Time) tea.Msg { return stopWaiting{} }))
	}
	return tea.Batch(cmds...)
}

func (m model) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	reply := func(kind string) { m.got.Replies = append(m.got.Replies, kind) }
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width, m.height = msg.Width, msg.Height
	case stopWaiting:
		m.blocking = 0
	case tea.BackgroundColorMsg:
		m.blocking = 0
		reply("background")
	case tea.CursorPositionMsg:
		reply("cursor")
	case tea.TerminalVersionMsg:
		reply("version")
	case tea.ModeReportMsg:
		reply(fmt.Sprintf("mode %d", msg.Mode.Mode()))
	case tea.KeyboardEnhancementsMsg:
		reply("keyboard")
	case tea.PasteMsg:
		m.got.Keys = append(m.got.Keys, msg.Content)
	case tea.KeyPressMsg:
		m.got.Keys = append(m.got.Keys, msg.String())
		if msg.String() == "q" {
			return m, tea.Quit
		}
	}
	return m, nil
}

func (m model) View() tea.View {
	var v tea.View
	v.AltScreen = true
	if m.blocking > 0 || m.width == 0 {
		return v
	}
	rows := make([]string, m.height)
	for i := range rows {
		text := fmt.Sprintf(" row %d of %d ", i+1, m.height)
		if i == 0 {
			text = fmt.Sprintf(" size %dx%d ", m.width, m.height)
		}
		// Three columns at each end hold the markers.
		text = fmt.Sprintf("%-*s", m.width-6, text)
		rows[i] = fmt.Sprintf("r%02d\x1b[1;38;2;%d;180;90;48;2;20;30;%dm%s\x1b[me%02d",
			i+1, 40+i*5, 60+i*4, text, i+1)
	}
	v.Content = strings.Join(rows, "\n")
	return v
}

func main() {
	blocking := flag.Duration("block", 0, "hold the screen back until the background color arrives or this time passes")
	flag.Parse()

	var options []tea.ProgramOption
	// Bubble Tea parses NO_COLOR as a boolean and ignores a value such as
	// "yes". The convention at no-color.org is any value that is not empty.
	if os.Getenv("NO_COLOR") != "" {
		options = append(options, tea.WithEnvironment(append(os.Environ(), "NO_COLOR=1")))
	}

	got := &report{Keys: []string{}, Replies: []string{}}
	if _, err := tea.NewProgram(model{blocking: *blocking, got: got}, options...).Run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if err := json.NewEncoder(os.Stderr).Encode(got); err != nil {
		os.Exit(1)
	}
}
