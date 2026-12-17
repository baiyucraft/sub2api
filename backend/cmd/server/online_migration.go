package main

import (
	"context"
	"encoding/json"
	"errors"
	"os"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/repository"
)

func runOnlineMigration(gatePath string) error {
	gate, err := repository.ReadOnlineMigrationGate(gatePath, Commit)
	if err != nil {
		return err
	}
	cfg, err := config.LoadForBootstrap()
	if err != nil {
		return errors.New("invalid migration configuration")
	}
	result, err := gate.Apply(context.Background(), cfg)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(result)
}
