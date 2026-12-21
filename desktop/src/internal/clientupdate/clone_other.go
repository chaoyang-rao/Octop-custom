//go:build !darwin && !linux

package clientupdate

import "os"

func cloneRegularFile(_, _ string, _ os.FileMode) (bool, error) {
	return false, nil
}
