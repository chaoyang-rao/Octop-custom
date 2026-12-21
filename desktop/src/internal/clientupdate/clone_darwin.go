//go:build darwin

package clientupdate

import (
	"errors"
	"os"

	"golang.org/x/sys/unix"
)

func cloneRegularFile(source, target string, _ os.FileMode) (bool, error) {
	err := unix.Clonefile(source, target, unix.CLONE_NOFOLLOW)
	if err == nil {
		return true, nil
	}
	if errors.Is(err, os.ErrExist) {
		return false, err
	}
	// Fall back to io.Copy across volumes (EXDEV), on non-APFS filesystems
	// (ENOTSUP), or when ACL/permission constraints prevent clonefile.
	return false, nil
}
