//go:build linux || darwin || freebsd || openbsd || netbsd || dragonfly

package releasefile

import (
	"errors"
	"os"
	"syscall"
)

func TryLock(path string) (*os.File, error) {
	return tryLock(path, syscall.LOCK_EX)
}

func TrySharedLock(path string) (*os.File, error) {
	return tryLock(path, syscall.LOCK_SH)
}

func tryLock(path string, flags int) (*os.File, error) {
	file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(file.Fd()), flags|syscall.LOCK_NB); err != nil {
		_ = file.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return nil, nil
		}
		return nil, err
	}
	return file, nil
}
