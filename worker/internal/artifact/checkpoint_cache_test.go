package artifact

import (
	"log/slog"
	"os"
	"path/filepath"
	"testing"

	"github.com/stretchr/testify/require"
)

func checkpointFixture(t *testing.T, id, data string) Checkpoint {
	t.Helper()
	dir := t.TempDir()
	require.NoError(t, os.WriteFile(filepath.Join(dir, "image"), []byte(data), 0600))
	return Checkpoint{ID: id, Dir: dir}
}

func cacheHit(t *testing.T, cache *CheckpointCache, checkpoint Checkpoint) func() {
	t.Helper()
	path, release := cache.Acquire(checkpoint)
	require.NotEqual(t, checkpoint.Dir, path)
	require.FileExists(t, filepath.Join(path, "image"))
	require.NotNil(t, release)
	return release
}

func cacheMiss(t *testing.T, cache *CheckpointCache, checkpoint Checkpoint) {
	t.Helper()
	path, release := cache.Acquire(checkpoint)
	require.Equal(t, checkpoint.Dir, path)
	require.Nil(t, release)
	cache.copyWG.Wait()
}

func TestCheckpointCacheEvictsByConfiguredPolicy(t *testing.T) {
	for _, tc := range []struct{ policy, survivor string }{{"lru", "b"}, {"lfu", "a"}} {
		t.Run(tc.policy, func(t *testing.T) {
			a := checkpointFixture(t, "a", "a")
			b := checkpointFixture(t, "b", "b")
			c := checkpointFixture(t, "c", "c")
			cache, err := NewCheckpointCache(t.TempDir(), tc.policy, 2, []Checkpoint{a, b, c}, slog.Default())
			require.NoError(t, err)
			t.Cleanup(func() { require.NoError(t, cache.Close()) })

			cacheMiss(t, cache, a)
			cacheHit(t, cache, a)()
			cacheHit(t, cache, a)()
			cacheMiss(t, cache, b)
			cacheMiss(t, cache, c)

			require.Len(t, cache.entries, 2)
			require.Contains(t, cache.entries, tc.survivor)
			cacheHit(t, cache, c)()
			require.EqualValues(t, 2, cache.used)
		})
	}
}

func TestCheckpointCacheDoesNotEvictPinnedEntriesOrAdmitOversizedImages(t *testing.T) {
	a := checkpointFixture(t, "a", "a")
	b := checkpointFixture(t, "b", "b")
	large := checkpointFixture(t, "large", "large")
	cache, err := NewCheckpointCache(t.TempDir(), "lru", 1, []Checkpoint{a, b, large}, slog.Default())
	require.NoError(t, err)
	t.Cleanup(func() { require.NoError(t, cache.Close()) })
	cacheMiss(t, cache, a)
	release := cacheHit(t, cache, a)
	cacheMiss(t, cache, b)
	require.Contains(t, cache.entries, "a")
	release()
	cacheMiss(t, cache, large)
	require.Contains(t, cache.entries, "a")
	cacheMiss(t, cache, b)
	cacheHit(t, cache, b)()
	require.NotContains(t, cache.entries, "a")
	require.FileExists(t, filepath.Join(a.Dir, "image"))
}

func TestCheckpointCacheWithoutBudgetPreloadsEveryCheckpoint(t *testing.T) {
	a := checkpointFixture(t, "a", "first")
	b := checkpointFixture(t, "b", "second")
	cache, err := NewCheckpointCache(t.TempDir(), "lru", 0, []Checkpoint{a, b}, slog.Default())
	require.NoError(t, err)
	cacheHit(t, cache, a)()
	cacheHit(t, cache, b)()
	require.NoError(t, cache.Close())
	require.NoDirExists(t, cache.dir)
}
