package speech

import "testing"

func TestChunkerWaitsForACompleteSentence(t *testing.T) {
	chunker := NewChunker()
	if got := chunker.Write("The weather is mild, with a light breeze"); len(got) != 0 {
		t.Fatalf("spoke an incomplete first clause: %q", got)
	}
	if got := chunker.Write(" and no rain"); len(got) != 0 {
		t.Fatalf("spoke an incomplete sentence: %q", got)
	}
	got := chunker.Write(". Next")
	if len(got) != 1 || got[0] != "The weather is mild, with a light breeze and no rain." {
		t.Fatalf("chunks = %q", got)
	}
	if tail := chunker.Flush(); tail != "Next" {
		t.Fatalf("tail = %q", tail)
	}
}

func TestChunkerDoesNotSplitOnAbbreviationsOrNumbers(t *testing.T) {
	chunker := NewChunker()
	if got := chunker.Write("Version 3.14 is the pin. Dr. Smith"); len(got) != 1 {
		t.Fatalf("chunks = %q", got)
	}
	if got := chunker.Write(" arrived. "); len(got) != 1 || got[0] != "Dr. Smith arrived." {
		t.Fatalf("chunks = %q", got)
	}
}
