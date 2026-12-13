package toolsync

import (
	"context"
	"os"

	"github.com/haikeilabs/agentware/go/toolspec"
)

// SyncSpecs registers typed ToolSpecs, serialized as manifest v4 with
// cfg.SyncMode. It sends exactly what Sync would send for the same manifest
// bytes. To register typed specs as v3, pass toolspec.MarshalManifestV3's
// output to Sync.
func SyncSpecs(ctx context.Context, specs []toolspec.ToolSpec, cfg Config, expectTools bool) (Result, error) {
	manifest, err := toolspec.MarshalManifestV4(specs, cfg.SyncMode)
	if err != nil {
		return Result{}, err
	}
	return Sync(ctx, manifest, cfg, expectTools)
}

// SyncManifestFile reads a tool manifest file and registers it,
// sending exactly what Sync would send for the same manifest bytes. Errors
// reading the file are ordinary I/O errors.
func SyncManifestFile(ctx context.Context, path string, cfg Config, expectTools bool) (Result, error) {
	manifest, err := os.ReadFile(path)
	if err != nil {
		return Result{}, err
	}
	return Sync(ctx, manifest, cfg, expectTools)
}
