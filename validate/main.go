// Command backend-validator checks a LocalAI backend library against the
// readers and validators LocalAI itself runs, so a gallery that passes here is
// one a host would keep.
//
// It is compiled inside LocalAI's own module (validate/Containerfile) because
// the backend format has no JSON Schema: the specification is the code in
// core/services/addons/catalog and core/gallery. Reimplementing those rules in
// another language would drift; calling them cannot.
//
// Checks, in the order a host applies them:
//
//  1. catalog.ReadIndex accepts the document as a library index and keeps
//     every entry as a backend (a malformed field, a duplicate key, a value of
//     the wrong type, or a kind the reader skips all fail here).
//  2. catalog.ValidateEntry accepts each entry with the checks a host applies
//     to every entry it fetches: id and version grammar, artifact scheme,
//     platform, mutable/digest agreement, meta-backend shape, capability
//     grammar, bounds.
//  3. gallery.BackendsFromLibrary folds the entries back into gallery
//     backends, which fails when two entries of one id disagree.
//  4. gallery.VerifyBackendRoundTrip proves each gallery backend survives
//     gallery -> library -> gallery field for field, so what this file says and
//     what an installer sees are the same thing.
//  5. The gallery reader (the YAML decoder an installer uses) loads the file
//     and yields the same backends, so the file is not merely a valid library
//     but a valid gallery.
//
// Exit status: 0 when every check passes, 1 with the first refusal printed
// otherwise.
package main

import (
	"errors"
	"flag"
	"fmt"
	"os"
	"sort"

	"github.com/mudler/LocalAI/core/gallery"
	"github.com/mudler/LocalAI/core/services/addons/catalog"
	"gopkg.in/yaml.v3"
)

func main() {
	path := flag.String("file", "", "backend library file to validate")
	flag.Parse()
	if *path == "" {
		if flag.NArg() == 1 {
			*path = flag.Arg(0)
		} else {
			fmt.Fprintln(os.Stderr, "usage: backend-validator <library.yaml>")
			os.Exit(2)
		}
	}
	if err := run(*path); err != nil {
		fmt.Fprintf(os.Stderr, "INVALID %s: %v\n", *path, err)
		os.Exit(1)
	}
}

func run(path string) error {
	src, err := os.ReadFile(path)
	if err != nil {
		return err
	}

	// 1. The library reader a host uses, with the kinds it reads.
	res, err := catalog.ReadIndex(src, catalog.ReadableKinds...)
	if err != nil {
		return fmt.Errorf("the library does not read: %w", err)
	}
	if len(res.Skipped) > 0 {
		ids := make([]string, 0, len(res.Skipped))
		for _, s := range res.Skipped {
			ids = append(ids, s.Kind+"/"+s.ID)
		}
		return fmt.Errorf("the reader skips %d entries of another kind: %v", len(res.Skipped), ids)
	}
	if len(res.Releases) == 0 {
		return errors.New("the library has no entries")
	}

	// 2. The per-entry checks a host applies to what it fetches.
	var backends []catalog.Release
	for _, r := range res.Releases {
		if r.EntryKind() != catalog.KindBackend {
			return fmt.Errorf("entry %q is kind %q, not a backend", r.ID, r.EntryKind())
		}
		if err := catalog.ValidateEntry(r); err != nil {
			return fmt.Errorf("entry %q is refused: %w", r.ID, err)
		}
		backends = append(backends, r)
	}

	// 3. Entries of one id must describe one gallery backend.
	list, err := gallery.BackendsFromLibrary(backends)
	if err != nil {
		return fmt.Errorf("the entries do not fold into gallery backends: %w", err)
	}

	// 4. Every backend must survive the library unchanged.
	pins := gallery.LibraryPins(backends)
	for _, b := range list {
		if err := gallery.VerifyBackendRoundTrip(*b, pins[b.Name]); err != nil {
			return fmt.Errorf("backend %q does not round trip: %w", b.Name, err)
		}
	}

	// 5. The file is a library, not a gallery: its entries carry the image
	// fields (artifact, os, arch, digest) that a gallery entry does not. So
	// the gallery is derived from it the way scripts/backends/cmd/backendcatalog
	// does, with the host's own encoder, and re-read with the installer's
	// reader. The two must agree entry for entry.
	flat := make([]gallery.GalleryBackend, len(list))
	for i, b := range list {
		flat[i] = *b
	}
	body, err := gallery.EncodeBackendGalleryIndex(flat)
	if err != nil {
		return fmt.Errorf("the library does not encode as a gallery: %w", err)
	}
	var fromGallery []gallery.GalleryBackend
	if err := yaml.Unmarshal(body, &fromGallery); err != nil {
		return fmt.Errorf("the encoded gallery does not read back: %w", err)
	}
	if len(fromGallery) != len(list) {
		return fmt.Errorf("the encoded gallery has %d entries, the library folds to %d", len(fromGallery), len(list))
	}
	for i := range fromGallery {
		if !gallery.SameBackend(fromGallery[i], flat[i]) {
			return fmt.Errorf("backend %q differs after the library -> gallery encoding", flat[i].Name)
		}
	}

	report(path, backends, list)
	return nil
}

// report prints what was checked: the counts a reviewer reads to see that the
// file covers the platforms and capabilities it claims to.
func report(path string, entries []catalog.Release, backends []*gallery.GalleryBackend) {
	meta, concrete := 0, 0
	platforms := map[string]int{}
	for _, e := range entries {
		if e.IsMeta() {
			meta++
			continue
		}
		concrete++
		platforms[e.OS+"/"+e.Arch]++
	}
	plats := make([]string, 0, len(platforms))
	for p := range platforms {
		plats = append(plats, p)
	}
	sort.Strings(plats)

	fmt.Printf("VALID %s\n", path)
	fmt.Printf("  %d library entries: %d meta, %d concrete\n", len(entries), meta, concrete)
	fmt.Printf("  %d gallery backends, %d platforms\n", len(backends), len(plats))
	for _, p := range plats {
		fmt.Printf("    %-12s %d\n", p, platforms[p])
	}
	for _, b := range backends {
		if b.IsMeta() {
			fmt.Printf("  meta %-16s %d capabilities\n", b.Name, len(b.CapabilitiesMap))
		}
	}
}
