package earcon

import "testing"

func TestBuiltinsAreAudiblePCM(t *testing.T) {
	for _, name := range Names() {
		pcm, ok := Builtin(name)
		if !ok {
			t.Fatalf("missing builtin %q", name)
		}
		if len(pcm) < 1000 || len(pcm)%2 != 0 {
			t.Fatalf("%s length = %d", name, len(pcm))
		}
		nonzero := false
		for _, b := range pcm {
			if b != 0 {
				nonzero = true
				break
			}
		}
		if !nonzero {
			t.Fatalf("%s is silent", name)
		}
	}
	if _, ok := Builtin("unknown"); ok {
		t.Fatal("unknown cue should fail")
	}
	if _, ok := Builtin(""); !ok {
		t.Fatal("empty name should select the wake cue")
	}
}
