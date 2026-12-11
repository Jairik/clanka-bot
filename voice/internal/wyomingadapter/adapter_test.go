package wyomingadapter

import (
	"bufio"
	"context"
	"encoding/json"
	"net"
	"testing"
	"time"

	"github.com/Jairik/clanka-bot/voice/internal/bridge"
	"github.com/Jairik/clanka-bot/voice/internal/wyoming"
)

func TestWakeSendsPerModelThresholds(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	got := make(chan map[string]any, 1)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		line, err := bufio.NewReader(conn).ReadBytes('\n')
		if err != nil {
			return
		}
		var event struct {
			Type string         `json:"type"`
			Data map[string]any `json:"data"`
		}
		if json.Unmarshal(line, &event) == nil {
			got <- event.Data
		}
	}()

	client := wyoming.NewClient(ln.Addr().String(), wyoming.WithTimeout(time.Second))
	wake := NewWake(client, []string{"bitchbot"},
		map[string]float64{"bitchbot": 0.97},
		wyoming.Format{Rate: 16000, Width: 2, Channels: 1})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stream, err := wake.Open(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()

	select {
	case data := <-got:
		thresholds, ok := data["thresholds"].(map[string]any)
		if !ok {
			t.Fatalf("detect data has no thresholds: %v", data)
		}
		if got := thresholds["bitchbot"]; got != 0.97 {
			t.Fatalf("bitchbot threshold = %v, want 0.97", got)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("detect request was not written")
	}
}

func TestAllowsWakeFailsClosedWhenEmpty(t *testing.T) {
	var cfg bridge.LoopConfig
	if cfg.AllowsWake("clanker") {
		t.Fatal("an empty allowlist must not accept a detection")
	}
}
