package execution_test

import (
	"context"
	"errors"
	"io"
	"sync/atomic"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"

	"github.com/readie-project/readie/worker/internal/container"
	"github.com/readie-project/readie/worker/internal/execution"
	"github.com/readie-project/readie/worker/internal/executor"
)

type trailerTrackingConn struct {
	executor.Conn
	remaining    int
	trailerReads int
	trailerErr   error
}

func (c *trailerTrackingConn) Read(p []byte) (int, error) {
	if c.remaining == 0 {
		c.trailerReads++
		if c.trailerErr != nil {
			return 0, c.trailerErr
		}
		return c.Conn.Read(p)
	}
	n, err := c.Conn.Read(p)
	c.remaining -= n
	return n, err
}

func (d *pipeDialer) trackTrailer(raw executor.Conn) *trailerTrackingConn {
	return &trailerTrackingConn{Conn: raw, remaining: len(d.reply) + 2*executor.LengthBytes}
}

type closeCountingConn struct {
	executor.Conn
	closes atomic.Int32
}

func (c *closeCountingConn) Close() error {
	c.closes.Add(1)
	return c.Conn.Close()
}

func TestTracing_UnrecordedOrUnsampledAttemptsSkipTheTrailer(t *testing.T) {
	for _, mode := range []string{"disabled", "unsampled"} {
		t.Run(mode, func(t *testing.T) {
			var conn *trailerTrackingConn
			h := newHarness(t, execution.RunnerConfig{}, func(h *harness) {
				if mode == "unsampled" {
					provider := sdktrace.NewTracerProvider(sdktrace.WithSampler(sdktrace.NeverSample()))
					t.Cleanup(func() { require.NoError(t, provider.Shutdown(context.Background())) })
					h.tracer = provider.Tracer("worker")
				}
				h.dialer.wrapConn = func(raw executor.Conn) executor.Conn {
					conn = h.dialer.trackTrailer(raw)
					conn.trailerErr = io.ErrUnexpectedEOF
					return conn
				}
			})
			// A disabled tracer may inherit a sampled context without recording.
			ctx := trace.ContextWithSpanContext(context.Background(), trace.NewSpanContext(trace.SpanContextConfig{
				TraceID: trace.TraceID{1}, SpanID: trace.SpanID{1}, TraceFlags: trace.FlagsSampled, Remote: true,
			}))
			_, err := h.runner.Run(ctx, request(), &chunkSource{}, h.sink)
			require.NoError(t, err)
			require.NoError(t, h.runner.WaitPendingReleases(context.Background()))
			require.NotNil(t, conn)
			assert.Zero(t, conn.trailerReads)
			assert.Equal(t, []container.Outcome{container.OutcomeSuccess}, h.containers.Outcomes())
		})
	}
}

func TestTracing_AttemptFailuresIdentifyTheFailingPhase(t *testing.T) {
	for _, phase := range []string{"container acquire", "executor dial"} {
		t.Run(phase, func(t *testing.T) {
			recorder := tracetest.NewSpanRecorder()
			provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
			t.Cleanup(func() { require.NoError(t, provider.Shutdown(context.Background())) })
			failure := errors.New("phase failed")
			h := newHarness(t, execution.RunnerConfig{}, func(h *harness) {
				h.tracer = provider.Tracer("worker")
				if phase == "container acquire" {
					h.containers.acquireErr = failure
				} else {
					h.dialer.dialErr = failure
				}
			})
			_, err := h.runner.Run(context.Background(), request(), &chunkSource{}, h.sink)
			require.ErrorIs(t, err, failure)
			require.NoError(t, h.runner.WaitPendingReleases(context.Background()))

			var failed []string
			for _, span := range recorder.Ended() {
				if span.Status().Code == codes.Error {
					failed = append(failed, span.Name())
					var exception bool
					for _, event := range span.Events() {
						exception = exception || event.Name == "exception"
					}
					assert.True(t, exception)
				}
			}
			assert.ElementsMatch(t, []string{phase, "execution attempt"}, failed)
		})
	}
}

func TestTracing_OOMRetryHasSeparateAttemptsAndAParentEvent(t *testing.T) {
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	t.Cleanup(func() { require.NoError(t, provider.Shutdown(context.Background())) })
	tracer := provider.Tracer("worker")
	ctx, parent := tracer.Start(context.Background(), "request")
	h := newHarness(t, execution.RunnerConfig{WorkerMemTotal: 2 << 30}, func(h *harness) {
		h.tracer = tracer
		h.dialer.noReply = true
	})
	_, err := h.runner.Run(ctx, request(), &chunkSource{}, h.sink)
	require.Error(t, err)
	require.NoError(t, h.runner.WaitPendingReleases(context.Background()))
	parent.End()

	var allocations []int64
	for _, span := range recorder.Ended() {
		if span.Name() == "execution attempt" {
			assert.Equal(t, parent.SpanContext().SpanID(), span.Parent().SpanID())
			assert.Equal(t, codes.Error, span.Status().Code)
			attrs := attribute.NewSet(span.Attributes()...)
			alloc, _ := attrs.Value("mem_alloc")
			allocations = append(allocations, alloc.AsInt64())
		}
		if span.Name() == "request" {
			require.Len(t, span.Events(), 1)
			assert.Equal(t, "execution retrying after possible OOM", span.Events()[0].Name)
			assert.Equal(t, codes.Unset, span.Status().Code, "attempt errors do not directly mark the parent as failed")
		}
	}
	assert.Equal(t, []int64{512 << 20, 1 << 30}, allocations)
}

func TestTracing_ReleaseFailureDoesNotFailSuccessfulExecution(t *testing.T) {
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	t.Cleanup(func() { require.NoError(t, provider.Shutdown(context.Background())) })
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	h := newHarness(t, execution.RunnerConfig{ReleaseTimeout: 10 * time.Millisecond}, func(h *harness) {
		h.tracer = provider.Tracer("worker")
		h.containers.releaseDelay = time.Hour
	})
	_, err := h.runner.Run(ctx, request(), &chunkSource{}, h.sink)
	require.NoError(t, err)
	cancel()
	require.NoError(t, h.runner.WaitPendingReleases(context.Background()))

	spans := recorder.Ended()
	var attempt, release sdktrace.ReadOnlySpan
	for _, span := range spans {
		switch span.Name() {
		case "execution attempt":
			attempt = span
		case "container release":
			release = span
		}
	}
	require.NotNil(t, attempt)
	require.NotNil(t, release)
	assert.Equal(t, codes.Unset, attempt.Status().Code)
	assert.Equal(t, attempt.SpanContext().SpanID(), release.Parent().SpanID())
	assert.Equal(t, attempt.SpanContext().TraceID(), release.SpanContext().TraceID())
	assert.Equal(t, codes.Error, release.Status().Code)
	require.NotEmpty(t, release.Events())
	assert.Equal(t, "exception", release.Events()[0].Name)
	attrs := attribute.NewSet(release.Events()[0].Attributes...)
	message, _ := attrs.Value("exception.message")
	assert.Equal(t, context.DeadlineExceeded.Error(), message.AsString(), "release is detached from request cancellation")
}

// A client that stalls while reading the final frames used to keep the
// container busy until its call ended, because release waited for the response.
// The container is released at once, and only that call's executor timings are
// given up once the response wait expires.
func TestTracing_AStalledResponseDoesNotHoldTheContainer(t *testing.T) {
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	t.Cleanup(func() { require.NoError(t, provider.Shutdown(context.Background())) })
	h := newHarness(t, execution.RunnerConfig{ReleaseTimeout: 300 * time.Millisecond}, func(h *harness) {
		h.tracer = provider.Tracer("worker")
	})
	responseDone := make(chan struct{}) // never closed: the client is not reading
	req := request()
	req.ResponseDone = responseDone

	result, err := h.runner.Run(context.Background(), req, &chunkSource{}, h.sink)
	require.NoError(t, err)

	require.Eventually(t, func() bool { return len(h.containers.Outcomes()) == 1 }, 150*time.Millisecond, 5*time.Millisecond,
		"release must not wait for the response to finish")

	followUp := request()
	followUp.ContainerID = result.Handle.ID
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	_, err = h.runner.Run(ctx, followUp, &chunkSource{}, h.sink)
	require.NoError(t, err, "a call on the same container must not wait for the stalled response")

	require.NoError(t, h.runner.WaitPendingReleases(context.Background()))
	// Only the follow-up reports executor timings: the stalled call gave up
	// waiting for its response, and the follow-up had no response to wait for.
	reported := 0
	for _, span := range recorder.Ended() {
		if span.Name() == "executor execution" {
			reported++
		}
	}
	assert.Equal(t, 1, reported)
}

// Closing the socket moved behind telemetry collection, so it must still close
// on every path that collects.
func TestTracing_TheExecutorSocketClosesAfterCollection(t *testing.T) {
	provider := sdktrace.NewTracerProvider()
	t.Cleanup(func() { require.NoError(t, provider.Shutdown(context.Background())) })
	var conn *closeCountingConn
	h := newHarness(t, execution.RunnerConfig{ReleaseTimeout: 100 * time.Millisecond}, func(h *harness) {
		h.tracer = provider.Tracer("worker")
		h.dialer.wrapConn = func(raw executor.Conn) executor.Conn {
			conn = &closeCountingConn{Conn: raw}
			return conn
		}
	})
	req := request()
	req.ResponseDone = make(chan struct{}) // collection gives up when the wait expires

	_, err := h.runner.Run(context.Background(), req, &chunkSource{}, h.sink)
	require.NoError(t, err)
	require.NoError(t, h.runner.WaitPendingReleases(context.Background()))
	require.NotNil(t, conn)
	assert.Positive(t, conn.closes.Load(), "the connection is closed once collection ends")
}
