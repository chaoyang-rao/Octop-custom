//go:build linux

package clientupdate

import (
	"errors"
	"os"

	"golang.org/x/sys/unix"
)

func cloneRegularFile(source, target string, mode os.FileMode) (bool, error) {
	input, err := os.Open(source)
	if err != nil {
		return false, err
	}
	defer input.Close()
	output, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
	if err != nil {
		if errors.Is(err, os.ErrExist) {
			return false, err
		}
		return false, nil
	}
	err = unix.IoctlFileClone(int(output.Fd()), int(input.Fd()))
	closeErr := output.Close()
	if err == nil {
		if closeErr != nil {
			_ = os.Remove(target)
			return false, closeErr
		}
		return true, nil
	}
	_ = os.Remove(target)
	return false, nil
}
