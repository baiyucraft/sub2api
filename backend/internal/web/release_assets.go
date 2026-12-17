//go:build embed

package web

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/Wei-Shaw/sub2api/internal/pkg/releasefile"
)

type assetGeneration struct {
	Instance string   `json:"instance"`
	Files    []string `json:"files"`
}

type assetHistory struct {
	Active      string            `json:"active"`
	Previous    string            `json:"previous"`
	Generations []assetGeneration `json:"generations"`
}

func retainReleaseAssets(assets fs.FS, directory, instance, marker string) error {
	if instance == "" {
		return os.ErrInvalid
	}
	if err := os.MkdirAll(directory, 0700); err != nil {
		return err
	}
	if info, err := os.Lstat(directory); err != nil || !info.IsDir() {
		return os.ErrInvalid
	}
	lock, err := releasefile.TryLock(filepath.Join(directory, ".publish.lock"))
	if err != nil {
		return err
	}
	if lock == nil {
		return errors.New("release assets publication in progress")
	}
	defer lock.Close()
	path := filepath.Join(directory, ".generations.json")
	var history assetHistory
	data, err := os.ReadFile(path)
	if err == nil {
		if json.Unmarshal(data, &history) != nil || len(history.Generations) == 0 {
			return errors.New("invalid release assets history")
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	activeData, err := os.ReadFile(marker)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	active := strings.TrimSpace(string(activeData))
	if active != "" && active != history.Active {
		history.Previous, history.Active = history.Active, active
	}
	entries, err := fs.ReadDir(assets, ".")
	if err != nil {
		return err
	}
	current := assetGeneration{Instance: instance}
	for _, entry := range entries {
		if entry.Type().IsRegular() && isFingerprintedEmbeddedAssetPath("assets/"+entry.Name()) {
			current.Files = append(current.Files, entry.Name())
		}
	}
	if len(current.Files) == 0 {
		return errors.New("missing release assets")
	}
	keep := []assetGeneration{current}
	for _, prior := range history.Generations {
		if prior.Instance == instance {
			if !slices.Equal(prior.Files, current.Files) {
				return errors.New("release instance assets changed")
			}
			continue
		}
		if len(keep) < 3 || prior.Instance == history.Active || prior.Instance == history.Previous {
			keep = append(keep, prior)
		}
	}
	history.Generations = keep
	if err := publishReleaseAssets(assets, directory); err != nil {
		return err
	}
	data, err = json.Marshal(history)
	if err != nil {
		return err
	}
	if err := releasefile.Write(path, data); err != nil {
		return err
	}
	protected := make(map[string]bool)
	for _, generation := range keep {
		for _, name := range generation.Files {
			protected[name] = true
		}
	}
	files, err := os.ReadDir(directory)
	if err != nil {
		return err
	}
	for _, entry := range files {
		name := entry.Name()
		if protected[name] || !entry.Type().IsRegular() || !isFingerprintedEmbeddedAssetPath("assets/"+name) {
			continue
		}
		if err := os.Remove(filepath.Join(directory, name)); err != nil {
			return err
		}
	}
	return nil
}
