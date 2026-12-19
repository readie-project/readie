// Command worker runs the checkpoint-restore worker node.
//
// It orchestrates executor containers on behalf of the router: accepting
// execution requests over gRPC, streaming them to a Python executor over a
// unix socket, and relaying results back.
package main

import (
	"context"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"syscall"

	"github.com/joho/godotenv"

	"github.com/readie-project/readie/worker/internal/app"
	"github.com/readie-project/readie/worker/internal/config"
	"github.com/readie-project/readie/worker/internal/logging"
	"github.com/readie-project/readie/worker/internal/telemetry"
)

func main() {
	// All cleanup lives in run: os.Exit skips deferred functions.
	if err := run(); err != nil {
		slog.Error("worker exited with an error", logging.KeyError, err)
		os.Exit(1)
	}
}

func run() error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	loadDotEnv()

	cfg, err := config.Load(os.Getenv)
	if err != nil {
		return fmt.Errorf("load configuration: %w", err)
	}

	log := logging.New(logging.Options{
		Level:  cfg.LogLevel,
		Format: cfg.LogFormat,
		Out:    os.Stdout,
	})

	tracingEnabled, err := telemetry.IsTracingEnabled(os.Getenv)
	if err != nil {
		return fmt.Errorf("load telemetry configuration: %w", err)
	}
	metricsEnabled, err := telemetry.IsMetricsEnabled(os.Getenv)
	if err != nil {
		return fmt.Errorf("load telemetry configuration: %w", err)
	}
	providers, err := telemetry.NewProviders(ctx, tracingEnabled, metricsEnabled)
	if err != nil {
		return fmt.Errorf("set up telemetry: %w", err)
	}
	defer func() {
		// Final export must survive cancellation of the signal context.
		flushCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), telemetry.ShutdownTimeout)
		defer cancel()
		if shutdownErr := providers.Shutdown(flushCtx); shutdownErr != nil {
			log.Warn("could not shut down OpenTelemetry", logging.KeyError, shutdownErr)
		}
	}()
	tracer := providers.Traces.Tracer("worker")
	meter := providers.Metrics.Meter("readie-worker")

	worker, err := app.New(ctx, cfg, log, tracer, app.Deps{Meter: meter})
	if err != nil {
		return fmt.Errorf("build worker: %w", err)
	}

	return worker.Run(ctx)
}

// loadDotEnv reads a local .env outside production.
//
// A missing file is not an error: the container image supplies its
// configuration through real environment variables, and the previous
// implementation aborted startup over an absent .env.
func loadDotEnv() {
	if os.Getenv("APP_ENV") == "production" {
		return
	}
	if err := godotenv.Load(); err != nil {
		slog.Debug("no .env file loaded", logging.KeyError, err)
	}
}
