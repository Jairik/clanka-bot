package audio

import (
	"context"
	"io"
)

// NullSink accepts and discards PCM. It is the headless fixture path: no host
// Pulse socket, no device, and no audio leaves the process. It is never the
// production default.
type NullSink struct{}

// Open returns a writer that discards every sample.
func (NullSink) Open(ctx context.Context, _ Format) (io.WriteCloser, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return nopWriteCloser{Writer: io.Discard}, nil
}

// SetVolume accepts an absolute percent and changes nothing.
func (NullSink) SetVolume(context.Context, int) error { return nil }

// Stop is a no-op.
func (NullSink) Stop(context.Context) error { return nil }

type nopWriteCloser struct {
	io.Writer
}

func (nopWriteCloser) Close() error { return nil }
