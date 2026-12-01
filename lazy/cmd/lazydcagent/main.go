// lazydcagent manages a running discord-agent daemon (servers, conversations,
// schedules, usage) from the terminal.
package main

import (
	"errors"
	"fmt"
	"os"

	"github.com/daviddwlee84/discord-agent/lazy/internal/cli"
)

func main() {
	err := cli.Root().Execute()
	if err == nil {
		return
	}
	fmt.Fprintln(os.Stderr, "lazydcagent:", err)
	var exit *cli.ExitError
	if errors.As(err, &exit) {
		os.Exit(exit.Code)
	}
	os.Exit(2) // flag and argument errors from cobra
}
