package releasefile

import (
	"errors"
	"os"

	"golang.org/x/sys/windows"
)

func TryLock(path string) (*os.File, error) {
	return tryLock(path, windows.LOCKFILE_EXCLUSIVE_LOCK)
}

func TrySharedLock(path string) (*os.File, error) {
	return tryLock(path, 0)
}

func tryLock(path string, flags uint32) (*os.File, error) {
	file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE, 0600)
	if err != nil {
		return nil, err
	}
	if err := windows.LockFileEx(windows.Handle(file.Fd()), flags|windows.LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, &windows.Overlapped{}); err != nil {
		_ = file.Close()
		if errors.Is(err, windows.ERROR_LOCK_VIOLATION) {
			return nil, nil
		}
		return nil, err
	}
	return file, nil
}
