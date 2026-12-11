// Package earcon synthesizes short local cues. The bridge ships a wake
// acknowledgement and two speaker-MCP sounds, so no cue file needs a data
// volume and no network call is involved.
package earcon

import (
	"encoding/binary"
	"math"
)

const (
	// SampleRate is the capture and cue rate the rest of the voice path uses.
	SampleRate = 16000
)

// PCM16 renders a sequence of tones as mono 16-bit little-endian PCM.
type tone struct {
	freqHz float64
	ms     int
}

func render(tones ...tone) []byte {
	var out []byte
	for _, t := range tones {
		n := SampleRate * t.ms / 1000
		start := len(out) / 2
		for i := 0; i < n; i++ {
			// A short raised-cosine envelope on both edges avoids clicks on
			// the Pi's speaker without changing the perceived cue.
			env := 1.0
			if i < 80 {
				env = 0.5 - 0.5*math.Cos(math.Pi*float64(i)/80)
			} else if i > n-80 {
				env = 0.5 - 0.5*math.Cos(math.Pi*float64(n-i)/80)
			}
			sample := int16(0.22 * env * 32767 * math.Sin(2*math.Pi*t.freqHz*float64(start+i)/SampleRate))
			var buf [2]byte
			binary.LittleEndian.PutUint16(buf[:], uint16(sample))
			out = append(out, buf[:]...)
		}
	}
	return out
}

var builtins = map[string][]byte{
	"wake":    render(tone{660, 80}, tone{880, 120}),
	"chime":   render(tone{660, 80}, tone{880, 120}),
	"success": render(tone{660, 70}, tone{880, 70}, tone{1320, 110}),
	"error":   render(tone{330, 140}, tone{220, 180}),
}

// Builtin returns a named cue, or the wake cue when name is empty. ok is false
// for an unknown name, so the MCP tool can answer without guessing.
func Builtin(name string) ([]byte, bool) {
	if name == "" {
		name = "wake"
	}
	pcm, ok := builtins[name]
	if !ok {
		return nil, false
	}
	return pcm, true
}

// Names lists the accepted built-in cue names.
func Names() []string {
	return []string{"wake", "chime", "success", "error"}
}
