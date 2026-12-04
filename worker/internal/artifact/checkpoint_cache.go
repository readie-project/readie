package artifact

import (
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"sync"
)

// CheckpointCache keeps copies of disk checkpoints on a worker-private memory mount.
type CheckpointCache struct {
	mu          sync.Mutex
	dir         string
	policy      string
	budget      int64
	used        int64
	accessOrder uint64
	entries     map[string]*cacheEntry
	sizes       map[string]int64
	log         *slog.Logger

	// Stage one copy at a time so concurrent misses cannot overcommit the mount.
	copying bool
	closed  bool
	copyWG  sync.WaitGroup
}

type cacheEntry struct {
	path     string
	size     int64
	lastUsed uint64
	hits     uint64
	pins     int
}

// NewCheckpointCache preloads all checkpoints when the budget is zero. With
// a budget, it starts empty and admits checkpoints on demand.
func NewCheckpointCache(root, policy string, budget int64, checkpoints []Checkpoint, log *slog.Logger) (*CheckpointCache, error) {
	dir, err := os.MkdirTemp(root, "readie-checkpoint-cache-")
	if err != nil {
		return nil, err
	}
	cache := &CheckpointCache{
		dir: dir, policy: policy, budget: budget, log: log,
		entries: make(map[string]*cacheEntry), sizes: make(map[string]int64),
	}
	for _, checkpoint := range checkpoints {
		size, err := checkpointSize(checkpoint.Dir)
		if err != nil {
			if budget == 0 {
				return nil, errors.Join(err, cache.Close())
			}
			cache.log.Warn("could not size checkpoint for cache", "checkpoint_id", checkpoint.ID, "error", err)
			continue
		}
		cache.sizes[checkpoint.ID] = size
		if budget == 0 {
			if err := cache.stage(checkpoint, size); err != nil {
				return nil, errors.Join(err, cache.Close())
			}
		}
	}
	return cache, nil
}

func checkpointSize(dir string) (int64, error) {
	var size int64
	err := fs.WalkDir(os.DirFS(dir), ".", func(_ string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		if !entry.Type().IsRegular() {
			return fmt.Errorf("unsupported checkpoint file type: %s", entry.Name())
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		size += info.Size()
		return nil
	})
	return size, err
}

// Acquire returns a pinned cached directory or the original disk directory.
// On a miss, an eligible copy is staged in the background.
func (c *CheckpointCache) Acquire(checkpoint Checkpoint) (string, func()) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed {
		return checkpoint.Dir, nil
	}
	c.accessOrder++
	if entry := c.entries[checkpoint.ID]; entry != nil {
		entry.lastUsed = c.accessOrder
		entry.hits++
		entry.pins++
		return entry.path, sync.OnceFunc(func() {
			c.mu.Lock()
			defer c.mu.Unlock()
			entry.pins--
		})
	}
	size, known := c.sizes[checkpoint.ID]
	if c.budget > 0 && known && size <= c.budget && !c.copying && c.makeRoom(size) {
		c.copying = true
		c.copyWG.Add(1)
		go func() {
			if err := c.stage(checkpoint, size); err != nil {
				c.log.Warn("could not cache checkpoint", "checkpoint_id", checkpoint.ID, "error", err)
			}
		}()
	}
	return checkpoint.Dir, nil
}

// makeRoom evicts unpinned entries until a new copy fits. A failed eviction
// keeps the entry charged against the budget and skips this admission.
func (c *CheckpointCache) makeRoom(size int64) bool {
	for c.used > c.budget-size {
		var victimID string
		var victim *cacheEntry
		for id, entry := range c.entries {
			if entry.pins == 0 && (victim == nil || c.evictBefore(entry, victim)) {
				victimID, victim = id, entry
			}
		}
		if victim == nil {
			return false
		}
		if err := os.RemoveAll(victim.path); err != nil {
			// Drop the partial copy from lookup and keep its bytes charged until shutdown.
			delete(c.entries, victimID)
			c.log.Warn("could not evict cached checkpoint", "checkpoint_id", victimID, "error", err)
			return false
		}
		delete(c.entries, victimID)
		c.used -= victim.size
	}
	return true
}

func (c *CheckpointCache) evictBefore(entry, victim *cacheEntry) bool {
	if c.policy == "lfu" && entry.hits != victim.hits {
		return entry.hits < victim.hits
	}
	return entry.lastUsed < victim.lastUsed
}

func (c *CheckpointCache) stage(checkpoint Checkpoint, size int64) error {
	if c.budget > 0 {
		defer c.copyWG.Done()
	}
	dir, err := os.MkdirTemp(c.dir, "checkpoint-")
	if err == nil {
		err = os.CopyFS(dir, os.DirFS(checkpoint.Dir))
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.copying = false
	if err != nil {
		if dir != "" {
			if cleanupErr := os.RemoveAll(dir); cleanupErr != nil {
				err = errors.Join(err, cleanupErr)
				c.used += size
			}
		}
		return err
	}
	c.accessOrder++
	c.entries[checkpoint.ID] = &cacheEntry{path: dir, size: size, lastUsed: c.accessOrder, hits: 1}
	c.used += size
	return nil
}

// Close removes the worker's private cache once pending copies finish and
// all sandboxes have released their pins.
func (c *CheckpointCache) Close() error {
	c.mu.Lock()
	c.closed = true
	c.mu.Unlock()
	c.copyWG.Wait()
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, entry := range c.entries {
		if entry.pins != 0 {
			return errors.New("checkpoint cache still in use by a sandbox")
		}
	}
	return os.RemoveAll(c.dir)
}
