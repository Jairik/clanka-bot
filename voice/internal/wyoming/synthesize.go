package wyoming

// SynthesisOption adjusts one synthesize request.
type SynthesisOption func(map[string]any)

// MinRate and MaxRate bound the speech-rate multiplier accepted by the TTS
// service. Values outside the range are clamped before they reach the wire.
const (
	MinRate = 0.5
	MaxRate = 2.0
)

// WithRate sends the speech-rate multiplier. The TTS server resamples its
// output, so the PCM stays at the announced rate and playback needs no change.
func WithRate(rate float64) SynthesisOption {
	return func(data map[string]any) {
		if rate < MinRate {
			rate = MinRate
		}
		if rate > MaxRate {
			rate = MaxRate
		}
		data["rate"] = rate
	}
}

func addRate(data map[string]any, opts []SynthesisOption) {
	for _, opt := range opts {
		if opt != nil {
			opt(data)
		}
	}
}
