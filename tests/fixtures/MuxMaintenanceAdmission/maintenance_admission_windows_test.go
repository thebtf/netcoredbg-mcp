//go:build windows

package daemon

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/thebtf/mcp-mux/muxcore/serverid"
	"golang.org/x/sys/windows"
)

// Compiled next to the pinned release's actual readers, on the disposable worker only.
// No listener, daemon, client, renderer, registry write, ACL change or ledger creation.
func TestNCD043AllocatedNamespaceAdmission(t *testing.T) {
	if os.Getenv("GITHUB_REPOSITORY") != "thebtf/netcoredbg-mcp" || os.Getenv("RUNNER_ENVIRONMENT") != "github-hosted" {
		t.Fatal("hosted fixture required")
	}
	root, control := os.Getenv("NCD043_NAMESPACE_ROOT"), os.Getenv("NCD043_CONTROL")
	if !filepath.IsAbs(root) || !strings.HasPrefix(filepath.Base(root), "n43-") || !strings.EqualFold(filepath.Dir(root), os.Getenv("LOCALAPPDATA")) || control != filepath.Join(root, "r", "p", "t", "mcp-mux-muxd.ctl.sock") {
		t.Fatal("not this run's allocated namespace")
	}
	present := func(path string) string {
		info, err := os.Lstat(path)
		if errors.Is(err, os.ErrNotExist) {
			return "absent"
		}
		if err != nil {
			return "unobservable"
		}
		if info.IsDir() {
			return "directory"
		}
		if info.Mode().IsRegular() {
			return "file"
		}
		return "other"
	}
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal("cannot read test account identity")
	}
	canonical := canonicalMaintenancePath(control)
	if canonical == "" {
		t.Fatal("cannot canonicalize original endpoint")
	}
	scope := maintenanceDigest("mcp-mux-maintenance-scope-v1", "mcp-mux", canonical)
	anchor := serverid.DaemonLockPath(filepath.Dir(canonical), "mcp-mux") + ".maintenance"
	dir := filepath.Join(anchor, scope[3:])
	ledger := filepath.Join(dir, "ledger.json")
	txn := maintenanceTransactionPath(ledger)
	states := func() map[string]string {
		return map[string]string{"anchor": present(anchor), "scope": present(dir), "ledger": present(ledger), "transaction": present(txn), "control": present(control)}
	}
	before := states()
	if before["anchor"] != "absent" || before["control"] != "absent" {
		t.Fatal("namespace was not freshly allocated")
	}
	var traversal []map[string]any
	var rejected string
	err = validateMaintenanceTraversal(maintenanceOriginalParent(control), 40, func(path string, info os.FileInfo, symbolic bool) error {
		check := validateMaintenanceWindowsPath(path, user.User.Sid, info, true, false, symbolic)
		label := filepath.Base(path)
		if filepath.Dir(path) == path {
			label = "volume-root"
		} else if strings.EqualFold(path, os.Getenv("USERPROFILE")) {
			label = "account-profile"
		} else if strings.EqualFold(path, root) {
			label = "owned-root"
		}
		traversal = append(traversal, map[string]any{"component": label, "directory": info.IsDir(), "symbolic": symbolic, "admitted": check == nil})
		if check != nil {
			rejected = label
		}
		return check
	})
	_, _, state, loadErr := readMaintenanceAuthority("mcp-mux", control)
	if state != nil {
		t.Fatal("unexpected pre-existing ledger")
	}
	after := states()
	for k, v := range before {
		if after[k] != v {
			t.Fatal("a read changed the fresh namespace: " + k)
		}
	}
	observation := map[string]any{"sourceSha": os.Getenv("GITHUB_SHA"), "muxCommit": "094bc5655fcffb2a2558651824da2ac58fe12927", "parentAdmitted": err == nil, "firstRejected": rejected, "traversal": traversal, "readAdmitted": loadErr == nil, "objectsBefore": before, "objectsAfter": after, "namespace": scope}
	data, err := json.Marshal(observation)
	if err != nil {
		t.Fatal(err)
	}
	out, err := os.OpenFile(os.Getenv("NCD043_OBSERVATION"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = out.Write(data); err != nil {
		out.Close()
		t.Fatal(err)
	}
	if err = out.Close(); err != nil {
		t.Fatal(err)
	}
	t.Logf("original parent admitted=%t; cold authority admitted=%t; first rejected component=%q", rejected == "" && len(traversal) > 0, loadErr == nil, rejected)
}
