package geo

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"math"
	"regexp"
	"strings"
	"testing"

	"github.com/jkreileder/titelheld/internal/store"
)

func quietLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

// testScope is the query shape the fakes below answer in. They answer from a
// table whatever they are asked, so any stable scope will do; the shapes that
// matter are asserted against the real client in TestCacheKeyCarriesTheQueryShape.
const testScope = "test"

// stubScope gives a fake Reverser the query shape the interface requires.
type stubScope struct{}

func (stubScope) CacheScope() string { return testScope }

// TestDecodePolyline uses the worked example from Google's specification, which
// is the only fixture whose expected output is independently known.
func TestDecodePolyline(t *testing.T) {
	t.Parallel()

	points, err := DecodePolyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
	if err != nil {
		t.Fatalf("DecodePolyline: %v", err)
	}

	want := []Point{
		{Lat: 38.5, Lon: -120.2},
		{Lat: 40.7, Lon: -120.95},
		{Lat: 43.252, Lon: -126.453},
	}

	if len(points) != len(want) {
		t.Fatalf("decoded %d points, want %d", len(points), len(want))
	}

	for i, expected := range want {
		if math.Abs(points[i].Lat-expected.Lat) > 1e-6 ||
			math.Abs(points[i].Lon-expected.Lon) > 1e-6 {
			t.Errorf("point %d = %+v, want %+v", i, points[i], expected)
		}
	}
}

func TestDecodePolylineRejectsGarbage(t *testing.T) {
	t.Parallel()

	tests := []struct {
		name    string
		encoded string
	}{
		{name: "truncated pair", encoded: "_p~iF"},
		{name: "byte below the printable range", encoded: "_p~iF\x01"},
		{name: "value never terminates", encoded: "\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()

			if _, err := DecodePolyline(tt.encoded); !errors.Is(err, ErrBadPolyline) {
				t.Errorf("DecodePolyline(%q) = %v, want ErrBadPolyline", tt.encoded, err)
			}
		})
	}
}

// An over-long polyline is refused before it sizes an allocation. The decoder
// derives its capacity hint from the input length, and the input comes from
// Strava rather than from anything this service controls.
//
// "??" is one point with a zero delta in both axes, so a long run of them
// stays at the origin: length is the only thing under test here, and a
// rejection cannot be coming from the coordinate-range check instead.
func TestDecodePolylineRejectsAnOverlongInput(t *testing.T) {
	t.Parallel()

	oversized := strings.Repeat("??", (maxEncodedPolylineBytes/2)+1)

	if len(oversized) <= maxEncodedPolylineBytes {
		t.Fatalf("test input is %d bytes, which does not exceed the %d-byte limit",
			len(oversized), maxEncodedPolylineBytes)
	}

	_, err := DecodePolyline(oversized)
	if !errors.Is(err, ErrBadPolyline) {
		t.Fatalf("DecodePolyline(%d bytes) = %v, want ErrBadPolyline", len(oversized), err)
	}

	if !strings.Contains(err.Error(), "exceeds") {
		t.Errorf("DecodePolyline rejected the input as %v, want the length guard", err)
	}
}

// An input exactly at the limit still decodes, so the guard bounds the input
// without narrowing what a real activity may carry.
func TestDecodePolylineAcceptsTheLimit(t *testing.T) {
	t.Parallel()

	atLimit := strings.Repeat("??", maxEncodedPolylineBytes/2)

	if len(atLimit) != maxEncodedPolylineBytes {
		t.Fatalf("test input is %d bytes, want exactly %d", len(atLimit), maxEncodedPolylineBytes)
	}

	points, err := DecodePolyline(atLimit)
	if err != nil {
		t.Fatalf("DecodePolyline(%d bytes) = %v, want no error", len(atLimit), err)
	}

	if len(points) != maxEncodedPolylineBytes/2 {
		t.Errorf("DecodePolyline decoded %d points, want %d", len(points), maxEncodedPolylineBytes/2)
	}
}

func TestDecodeEmptyPolyline(t *testing.T) {
	t.Parallel()

	points, err := DecodePolyline("")
	if err != nil || len(points) != 0 {
		t.Errorf("DecodePolyline(\"\") = %v, %v", points, err)
	}
}

func TestCacheKeyRounds(t *testing.T) {
	t.Parallel()

	tests := []struct {
		point Point
		want  string
	}{
		{point: Point{Lat: 0, Lon: 0}, want: "v2_test_0.000,0.000"},
		{point: Point{Lat: 0.0503, Lon: 0.0002}, want: "v2_test_0.050,0.000"},
		{point: Point{Lat: 1.23456, Lon: 6.78901}, want: "v2_test_1.235,6.789"},
		{point: Point{Lat: -1.23456, Lon: -6.78949}, want: "v2_test_-1.235,-6.789"},
		// Two points 50 m apart share a key, which is the whole point.
		{point: Point{Lat: 1.23451, Lon: 6.78912}, want: "v2_test_1.235,6.789"},
		// A negative that rounds to zero must not become "-0.000".
		{point: Point{Lat: -0.0001, Lon: -0.0002}, want: "v2_test_0.000,0.000"},
		// The antimeridian has two spellings and one cache entry.
		{point: Point{Lat: 1.2345, Lon: -180}, want: "v2_test_1.235,180.000"},
	}

	for _, tt := range tests {
		if got := CacheKey(testScope, tt.point); got != tt.want {
			t.Errorf("CacheKey(%+v) = %q, want %q", tt.point, got, tt.want)
		}
	}
}

// The key carries the query shape that produced the answer, so two shapes
// cannot share an entry and one shape cannot lose its entries to a rebuild.
//
// The scopes come from the real client here rather than from a fixture: the
// key is only as trustworthy as what [Nominatim] reports about itself.
func TestCacheKeyCarriesTheQueryShape(t *testing.T) {
	t.Parallel()

	point := Point{Lat: 48.123, Lon: 11.456}

	key := func(t *testing.T, cfg NominatimConfig) string {
		t.Helper()

		cfg.UserAgent = "titelheld-test/1.0 (test@example.invalid)"

		client, err := NewNominatim(cfg)
		if err != nil {
			t.Fatalf("NewNominatim: %v", err)
		}

		return CacheKey(client.CacheScope(), point)
	}

	shipped := key(t, NominatimConfig{})

	// The shipped shape, spelled out: a reader of a Firestore document ID can
	// tell which question it answers.
	if want := "v2_z16_hvst_48.123,11.456"; shipped != want {
		t.Errorf("the shipped key = %q, want %q", shipped, want)
	}

	// Stable for identical configuration: an unstable key empties the cache on
	// every restart and spends the rate-limit budget re-asking.
	if again := key(t, NominatimConfig{}); again != shipped {
		t.Errorf("the same configuration produced %q and %q", shipped, again)
	}

	// A coarser zoom reports coarser address fields, so its answer for this
	// cell is a different answer.
	if coarse := key(t, NominatimConfig{Zoom: 12}); coarse == shipped {
		t.Errorf("zoom 12 and zoom %d share the key %q", DefaultZoom, coarse)
	}

	// The order decides which of a response's fields becomes the name.
	reordered := key(t, NominatimConfig{
		PlaceFields: []string{"village", "hamlet", "suburb", "town"},
	})
	if reordered == shipped {
		t.Errorf("two resolution orders share the key %q", reordered)
	}

	// An explicit order that is the shipped one is the shipped question.
	if explicit := key(t, NominatimConfig{
		PlaceFields: []string{"hamlet", "village", "suburb", "town"},
	}); explicit != shipped {
		t.Errorf("the shipped order spelled out = %q, want %q", explicit, shipped)
	}

	// A key becomes a Firestore document ID, which may not contain a slash.
	for _, candidate := range []string{shipped, reordered, key(t, NominatimConfig{Zoom: 12})} {
		if strings.ContainsRune(candidate, '/') {
			t.Errorf("key %q contains a slash, which no document ID may carry", candidate)
		}
	}
}

// A longitude that wrapped east and one that wrapped west describe the same
// meridian, and a cache holds one entry per place.
func TestRoundCanonicalizesTheAntimeridian(t *testing.T) {
	t.Parallel()

	if round(-180) != round(180) {
		t.Errorf("round(-180) = %v and round(180) = %v are two keys for one meridian",
			round(-180), round(180))
	}
}

// A cached answer is only valid for the service that gave it: two geocoders
// answer one coordinate with two different names, so a scope that ignores the
// endpoint hands one service's answer back for the other's question.
func TestTheCacheScopeCarriesTheEndpoint(t *testing.T) {
	t.Parallel()

	scope := func(t *testing.T, baseURL string) string {
		t.Helper()

		client, err := NewNominatim(NominatimConfig{
			UserAgent: "titelheld-test/1.0 (test@example.invalid)",
			BaseURL:   baseURL,
		})
		if err != nil {
			t.Fatalf("NewNominatim: %v", err)
		}

		return client.CacheScope()
	}

	// The public endpoint keeps the shape it already writes — unset, spelled
	// out, or with a trailing slash — so the shipped deployment does not start
	// from an empty cache and re-spend the rate-limit budget.
	shipped := scope(t, "")

	if want := "z16_hvst"; shipped != want {
		t.Errorf("the shipped scope = %q, want %q", shipped, want)
	}

	for _, spelling := range []string{DefaultNominatimBaseURL, DefaultNominatimBaseURL + "/"} {
		if got := scope(t, spelling); got != shipped {
			t.Errorf("base URL %q has the scope %q, want the shipped %q", spelling, got, shipped)
		}
	}

	self := scope(t, "https://nominatim.example.invalid")
	other := scope(t, "https://geocoder.example.invalid")

	for _, private := range []string{self, other} {
		if private == shipped {
			t.Errorf("a private endpoint shares the public endpoint's scope %q", shipped)
		}
	}

	if self == other {
		t.Errorf("two different geocoding services share the scope %q", self)
	}

	// Stable for identical configuration: an unstable scope empties the cache
	// on every restart.
	if again := scope(t, "https://nominatim.example.invalid"); again != self {
		t.Errorf("one base URL produced the scopes %q and %q", self, again)
	}

	// The scope becomes part of a Firestore document ID: a base URL's own
	// punctuation would have the store hash the whole key instead of leaving it
	// readable, which is why the endpoint travels as a hash and not as itself.
	if !regexp.MustCompile(`^[A-Za-z0-9_]+$`).MatchString(self) {
		t.Errorf("scope %q carries a character a readable document ID may not", self)
	}
}

// The order token is one letter per key, and two orders may not share one:
// "city", "city_district" and "county" all begin with the same letter, so the
// tokens are assigned rather than derived.
func TestEveryAddressFieldHasItsOwnToken(t *testing.T) {
	t.Parallel()

	seen := make(map[byte]string, len(addressFields))

	for _, field := range addressFields {
		if field.token == 0 {
			t.Errorf("address key %q has no cache-key token", field.key)

			continue
		}

		if other, ok := seen[field.token]; ok {
			t.Errorf("address keys %q and %q share the token %q", other, field.key, field.token)
		}

		seen[field.token] = field.key
	}
}

// The samples are spread by distance traveled, not by vertex index, and both
// endpoints are left out.
//
// The fixture is a straight synthetic track whose vertices are deliberately
// bunched at one end: index spacing would put five of the six interior samples
// inside the bunch, and equal-arc spacing puts them at even fractions of the
// length whatever the vertices do. Its farthest point from the start is its
// last point, so the endpoint rule applies to that sample too.
func TestSamplePoints(t *testing.T) {
	t.Parallel()

	if got := SamplePoints(nil, 0); got != nil {
		t.Errorf("SamplePoints(nil) = %v, want nil", got)
	}

	points := []Point{
		{Lat: 0, Lon: 0.0000},
		{Lat: 0, Lon: 0.0002},
		{Lat: 0, Lon: 0.0004},
		{Lat: 0, Lon: 0.0006},
		{Lat: 0, Lon: 0.0008},
		{Lat: 0, Lon: 0.0010},
		{Lat: 0, Lon: 0.0700},
	}

	samples := SamplePoints(points, 0)

	// The six interior samples and nothing else: the farthest point from the
	// start is the last point here, and an endpoint is dropped rather than
	// replaced.
	if len(samples) != DefaultSampleCount {
		t.Fatalf("sampled %d points, want %d: %+v", len(samples), DefaultSampleCount, samples)
	}

	for index, sample := range samples {
		if sample == points[0] || sample == points[len(points)-1] {
			t.Errorf("sample %d = %+v, which is an endpoint of the track", index, sample)
		}
	}

	// A straight track along the equator, so the fraction of the length is
	// the fraction of the longitude span.
	for step := 1; step <= DefaultSampleCount; step++ {
		want := 0.07 * float64(step) / float64(DefaultSampleCount+1)

		if got := samples[step-1].Lon; math.Abs(got-want) > 1e-6 {
			t.Errorf("sample %d is at lon %.6f, want %.6f — the samples are not equally spaced by arc length",
				step, got, want)
		}
	}
}

// An endpoint is a cell, not a float. A ride that overshoots its finish and
// doubles back has a farthest point that is not the last vertex and is not
// equal to it, yet resolves to the same settlement — the cache cell is the
// cache's own notion of "the same place", and the finish's cell is where the
// athlete stopped.
func TestSamplesLeaveTheEndpointCells(t *testing.T) {
	t.Parallel()

	// Ten kilometers east, 100 m past the finish, and back to it.
	track := []Point{
		{Lat: 0, Lon: 0.00000},
		{Lat: 0, Lon: 0.09000},
		{Lat: 0, Lon: 0.10045},
		{Lat: 0, Lon: 0.09955},
	}

	first, last := cellOf(track[0]), cellOf(track[len(track)-1])

	samples := SamplePoints(track, 0)
	if len(samples) == 0 {
		t.Fatal("an 11 km ride was sampled nowhere at all")
	}

	for index, sample := range samples {
		if at := cellOf(sample); at == first || at == last {
			t.Errorf("sample %d at %+v is in %+v, the cell the ride began or ended in",
				index, sample, at)
		}
	}
}

// A segment across the antimeridian is 11 km long, and every sample on it
// belongs in that 11 km.
//
// The two vertices are 0.1° apart the short way and 359.9° apart as raw
// numbers, so an interpolation over the raw difference walks the whole globe
// and puts the middle sample off West Africa — a coordinate the ride never
// visited, handed to the geocoder and cached under its own key.
func TestSampleAcrossTheAntimeridian(t *testing.T) {
	t.Parallel()

	points := []Point{{Lat: 0, Lon: 179.95}, {Lat: 0, Lon: -179.95}}

	// Three interior samples: one short of 180°, one on it, one past it, so a
	// fix that only handles the delta and not the wrap is still caught.
	samples := SamplePoints(points, 3)

	// Three, and only three: the farthest point is the segment's own end, and
	// an endpoint is never sampled.
	if len(samples) != 3 {
		t.Fatalf("sampled %d points, want 3: %+v", len(samples), samples)
	}

	for index, sample := range samples {
		if math.Abs(sample.Lon) <= 179 {
			t.Errorf("sample %d is at lon %.4f, want the segment's own neighborhood (|lon| > 179)",
				index, sample.Lon)
		}

		if math.Abs(sample.Lon) > 180 {
			t.Errorf("sample %d is at lon %.4f, which is not a longitude", index, sample.Lon)
		}

		// Every sample is on the segment, so none is farther from either end
		// than the segment is long.
		if d := Distance(points[0], sample); d > 12000 {
			t.Errorf("sample %d is %.0f m from the start of an 11 km segment", index, d)
		}
	}
}

// The count is configuration, and the request budget per activity is not.
func TestSampleCountIsBounded(t *testing.T) {
	t.Parallel()

	// A straight track: its farthest point is its last point, so the count is
	// the interior samples alone.
	points := []Point{{Lat: 0, Lon: 0}, {Lat: 0, Lon: 0.05}, {Lat: 0, Lon: 0.1}}

	if got := len(SamplePoints(points, 2)); got != 2 {
		t.Errorf("a count of 2 sampled %d points, want 2", got)
	}

	if got := len(SamplePoints(points, 0)); got != DefaultSampleCount {
		t.Errorf("the default sampled %d points, want %d", got, DefaultSampleCount)
	}

	// The ceiling holds wherever the farthest point falls: it is one request
	// on top of the interior samples, and never more.
	loop := []Point{
		{Lat: 0, Lon: 0},
		{Lat: 0.01, Lon: 0.05},
		{Lat: 0.02, Lon: 0.1},
		{Lat: 0.05, Lon: 0.04},
		{Lat: 0, Lon: 0},
	}

	if got := len(SamplePoints(loop, MaxSampleCount)); got > MaxSampleCount+1 {
		t.Errorf("the maximum count sampled %d points, want at most %d", got, MaxSampleCount+1)
	}
}

// A track of one point is a track that is nothing but its own endpoints, and
// an endpoint is never geocoded.
func TestSampleSinglePoint(t *testing.T) {
	t.Parallel()

	if samples := SamplePoints([]Point{{Lat: 1, Lon: 2}}, 0); len(samples) != 0 {
		t.Errorf("a track of one point sampled %+v, want nothing", samples)
	}
}

// A track that never moves has no arc to spread samples along, and its only
// point is where the athlete started and finished.
func TestSampleStandstill(t *testing.T) {
	t.Parallel()

	standstill := []Point{{Lat: 1, Lon: 2}, {Lat: 1, Lon: 2}, {Lat: 1, Lon: 2}}

	if samples := SamplePoints(standstill, 0); len(samples) != 0 {
		t.Errorf("a standstill sampled %+v, want nothing", samples)
	}
}

// Distance is the haversine over the two axes, so a sample placed by arc
// length is placed by the ride's own geometry.
func TestDistance(t *testing.T) {
	t.Parallel()

	// A tenth of a degree of longitude at the equator is about 11.1 km.
	if got := Distance(Point{}, Point{Lon: 0.1}); math.Abs(got-11119.5) > 5 {
		t.Errorf("Distance over 0.1° of longitude = %.1f m, want about 11119.5", got)
	}

	// The same span of latitude is the same distance, anywhere.
	if got := Distance(Point{Lat: 48}, Point{Lat: 48.1}); math.Abs(got-11119.5) > 5 {
		t.Errorf("Distance over 0.1° of latitude = %.1f m, want about 11119.5", got)
	}

	// Longitude converges toward the pole; the same span is shorter there.
	if got := Distance(Point{Lat: 60}, Point{Lat: 60, Lon: 0.1}); math.Abs(got-5560) > 20 {
		t.Errorf("Distance over 0.1° of longitude at 60° = %.1f m, want about 5560", got)
	}

	if got := Distance(Point{Lat: 1, Lon: 2}, Point{Lat: 1, Lon: 2}); got != 0 {
		t.Errorf("Distance to the same point = %v, want 0", got)
	}
}

// fakeReverser records what it was asked and answers from a table.
type fakeReverser struct {
	stubScope

	calls  []Point
	places map[string]store.Place
	err    error
}

func (f *fakeReverser) Reverse(_ context.Context, point Point) (store.Place, error) {
	f.calls = append(f.calls, point)

	if f.err != nil {
		return store.Place{}, f.err
	}

	if place, ok := f.places[CacheKey(testScope, point)]; ok {
		return place, nil
	}

	return store.Place{Name: "Musterdorf", Kind: "village", Country: "Testland"}, nil
}

func newDescriber(t *testing.T, reverser Reverser) (*Describer, *store.Memory) {
	t.Helper()

	memory := store.NewMemory()

	describer, err := NewDescriber(DescriberConfig{
		Reverser: reverser, Cache: memory, Logger: quietLogger(),
	})
	if err != nil {
		t.Fatalf("NewDescriber: %v", err)
	}

	return describer, memory
}

func TestNewDescriberRequiresItsCollaborators(t *testing.T) {
	t.Parallel()

	if _, err := NewDescriber(DescriberConfig{Cache: store.NewMemory()}); err == nil {
		t.Error("NewDescriber without a reverser = nil error, want error")
	}
	if _, err := NewDescriber(DescriberConfig{Reverser: &fakeReverser{}}); err == nil {
		t.Error("NewDescriber without a cache = nil error, want error")
	}

	describer, err := NewDescriber(DescriberConfig{
		Reverser: &fakeReverser{}, Cache: store.NewMemory(),
	})
	if err != nil {
		t.Fatalf("NewDescriber: %v", err)
	}
	if describer.logger == nil {
		t.Error("NewDescriber left the logger unset")
	}
}

// A sample count above the maximum is refused rather than clamped: the
// per-activity request budget is the reason the bound exists, and a
// deployment that asked for more must hear about it at startup.
func TestNewDescriberBoundsTheSampleCount(t *testing.T) {
	t.Parallel()

	for _, count := range []int{-1, MaxSampleCount + 1} {
		_, err := NewDescriber(DescriberConfig{
			Reverser: &fakeReverser{}, Cache: store.NewMemory(), SampleCount: count,
		})
		if err == nil {
			t.Errorf("NewDescriber with a sample count of %d = nil error, want error", count)
		}
	}

	if _, err := NewDescriber(DescriberConfig{
		Reverser: &fakeReverser{}, Cache: store.NewMemory(), SampleCount: MaxSampleCount,
	}); err != nil {
		t.Errorf("NewDescriber with a sample count of %d = %v", MaxSampleCount, err)
	}
}

func TestDescribe(t *testing.T) {
	t.Parallel()

	reverser := &fakeReverser{places: map[string]store.Place{
		"0.000,0.000": {Name: "Musterdorf", Kind: "village", Region: "Musterregion", Country: "Testland"},
	}}

	describer, _ := newDescriber(t, reverser)

	summary, err := describer.Describe(t.Context(), "_p~iF~ps|U_ulLnnqC_mqNvxq`@")
	if err != nil {
		t.Fatalf("Describe: %v", err)
	}

	if summary.Empty() {
		t.Fatal("Describe returned an empty summary")
	}
	if summary.Country != "Testland" {
		t.Errorf("Country = %q", summary.Country)
	}
	if len(summary.Names()) == 0 {
		t.Error("Names() is empty")
	}
}

// An out-and-back puts several samples on the same rounded key; each place must
// be fetched once, because every fetch costs a second of the rate-limit budget.
func TestDescribeDeduplicatesByCacheKey(t *testing.T) {
	t.Parallel()

	reverser := &fakeReverser{}
	describer, _ := newDescriber(t, reverser)

	// An out-and-back: the outward and the homeward sample at the same distance
	// from the turn collapse onto one key. Long enough that the ride leaves the
	// cell it started in — one entirely inside that cell is sampled nowhere,
	// which is the endpoint rule and not a deduplication.
	points := []Point{
		{Lat: 0, Lon: 0.000},
		{Lat: 0, Lon: 0.004},
		{Lat: 0, Lon: 0.000},
	}

	samples := SamplePoints(points, 0)

	keys := make(map[string]struct{}, len(samples))
	for _, sample := range samples {
		keys[CacheKey(testScope, sample)] = struct{}{}
	}

	summary, err := describer.Describe(t.Context(), encodeForTest(points))
	if err != nil {
		t.Fatalf("Describe: %v", err)
	}

	if len(reverser.calls) != len(keys) {
		t.Errorf("reverse-geocoded %d times for %d distinct keys", len(reverser.calls), len(keys))
	}
	if summary.Empty() {
		t.Error("summary is empty")
	}
}

func TestDescribeUsesAndFillsTheCache(t *testing.T) {
	t.Parallel()

	reverser := &fakeReverser{}
	describer, memory := newDescriber(t, reverser)

	const encoded = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"

	if _, err := describer.Describe(t.Context(), encoded); err != nil {
		t.Fatalf("Describe: %v", err)
	}

	firstPass := len(reverser.calls)
	if firstPass == 0 {
		t.Fatal("nothing was reverse-geocoded")
	}

	// Everything is cached now, so a second pass must hit Nominatim zero times.
	if _, err := describer.Describe(t.Context(), encoded); err != nil {
		t.Fatalf("second Describe: %v", err)
	}

	if len(reverser.calls) != firstPass {
		t.Errorf("second pass made %d more requests, want 0", len(reverser.calls)-firstPass)
	}

	// The cache holds places, and the coordinates survive only as rounded keys.
	points, err := DecodePolyline(encoded)
	if err != nil {
		t.Fatalf("DecodePolyline: %v", err)
	}

	place, ok, err := memory.Place(t.Context(), CacheKey(testScope, SamplePoints(points, 0)[0]))
	if err != nil || !ok {
		t.Fatalf("cache lookup = %+v, %v, %v", place, ok, err)
	}
}

// An empty answer is cached too: asking again every time spends the budget on a
// question already answered.
func TestEmptyAnswersAreCached(t *testing.T) {
	t.Parallel()

	points := []Point{{Lat: 38.5, Lon: -120.2}, {Lat: 38.6, Lon: -120.3}}
	sampled := SamplePoints(points, 0)

	reverser := &fakeReverser{places: map[string]store.Place{}}
	for _, sample := range sampled {
		reverser.places[CacheKey(testScope, sample)] = store.Place{}
	}

	describer, memory := newDescriber(t, reverser)

	if _, err := describer.Describe(t.Context(), encodeForTest(points)); err != nil {
		t.Fatalf("Describe: %v", err)
	}

	_, ok, err := memory.Place(t.Context(), CacheKey(testScope, sampled[0]))
	if err != nil {
		t.Fatalf("cache lookup: %v", err)
	}
	if !ok {
		t.Error("an empty answer was not cached")
	}
}

func TestDescribeWithoutAPolyline(t *testing.T) {
	t.Parallel()

	reverser := &fakeReverser{}
	describer, _ := newDescriber(t, reverser)

	summary, err := describer.Describe(t.Context(), "")
	if err != nil {
		t.Fatalf("Describe: %v", err)
	}

	if !summary.Empty() || len(reverser.calls) != 0 {
		t.Errorf("an indoor ride must resolve to nothing, got %+v after %d calls",
			summary, len(reverser.calls))
	}
}

func TestDescribeReportsFailures(t *testing.T) {
	t.Parallel()

	t.Run("bad polyline", func(t *testing.T) {
		t.Parallel()

		describer, _ := newDescriber(t, &fakeReverser{})

		if _, err := describer.Describe(t.Context(), "_p~iF"); !errors.Is(err, ErrBadPolyline) {
			t.Errorf("Describe = %v, want ErrBadPolyline", err)
		}
	})

	t.Run("reverser failure", func(t *testing.T) {
		t.Parallel()

		wantErr := errors.New("nominatim unreachable")
		describer, _ := newDescriber(t, &fakeReverser{err: wantErr})

		// Three points, so the track has interior samples to fail on.
		if _, err := describer.Describe(t.Context(), "_p~iF~ps|U_ulLnnqC_mqNvxq`@"); !errors.Is(err, wantErr) {
			t.Errorf("Describe = %v, want %v", err, wantErr)
		}
	})
}

func TestSummaryNamesAreDistinct(t *testing.T) {
	t.Parallel()

	summary := Summary{
		Along: []store.Place{
			{Name: "Musterdorf"},
			{Name: "Musterstadt"},
			{Name: "Musterdorf"},
			{Name: ""},
			{Name: "Musterweiler"},
		},
	}

	names := summary.Names()
	want := []string{"Musterdorf", "Musterstadt", "Musterweiler"}

	if len(names) != len(want) {
		t.Fatalf("Names() = %v, want %v", names, want)
	}

	for i := range want {
		if names[i] != want[i] {
			t.Errorf("Names()[%d] = %q, want %q", i, names[i], want[i])
		}
	}
}

// encodeForTest produces an encoded polyline from points, so route fixtures can
// be written as coordinates rather than as opaque strings.
func encodeForTest(points []Point) string {
	var (
		encoded  []byte
		lat, lon int
	)

	for _, point := range points {
		latE5 := int(math.Round(point.Lat * polylinePrecision))
		lonE5 := int(math.Round(point.Lon * polylinePrecision))

		encoded = appendValue(encoded, latE5-lat)
		encoded = appendValue(encoded, lonE5-lon)

		lat, lon = latE5, lonE5
	}

	return string(encoded)
}

func appendValue(dst []byte, value int) []byte {
	shifted := value << 1
	if value < 0 {
		shifted = ^shifted
	}

	for shifted >= 0x20 {
		dst = append(dst, byte((0x20|(shifted&0x1f))+63))
		shifted >>= 5
	}

	return append(dst, byte(shifted+63))
}

// A byte outside the polyline alphabet, or a coordinate the format cannot
// legitimately carry, must fail rather than decode into a plausible position
// that then gets geocoded.
func TestDecodePolylineRejectsOutOfRangeInput(t *testing.T) {
	t.Parallel()

	tests := []struct {
		name    string
		encoded string
	}{
		{name: "byte above the alphabet", encoded: "_p~iF~ps|U\x7f\x7f"},
		{name: "utf-8 continuation byte", encoded: "_p~iF~ps|U\xc3\xa9"},
		{name: "value wider than the format allows", encoded: "\xfe\xfe\xfe\xfe\xfe\xfe\xfe\xfe"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()

			if _, err := DecodePolyline(tt.encoded); !errors.Is(err, ErrBadPolyline) {
				t.Errorf("DecodePolyline(%q) = %v, want ErrBadPolyline", tt.encoded, err)
			}
		})
	}
}

func TestDecodePolylineRejectsImpossibleCoordinates(t *testing.T) {
	t.Parallel()

	// A latitude past the pole, encoded legitimately.
	encoded := encodeForTest([]Point{{Lat: 91, Lon: 0}})

	if _, err := DecodePolyline(encoded); !errors.Is(err, ErrBadPolyline) {
		t.Errorf("DecodePolyline of a 91° latitude = %v, want ErrBadPolyline", err)
	}

	// The extremes themselves stay valid.
	if _, err := DecodePolyline(encodeForTest([]Point{{Lat: 90, Lon: 180}})); err != nil {
		t.Errorf("DecodePolyline of the coordinate extremes = %v, want nil", err)
	}
}

// Seven samples 110 m apart are seven distinct cache keys that routinely
// resolve to one town. Along must list it once.
func TestAlongIsDeduplicatedByName(t *testing.T) {
	t.Parallel()

	reverser := &fakeReverser{}
	describer, _ := newDescriber(t, reverser)

	points := []Point{
		{Lat: 0.000, Lon: 0.000},
		{Lat: 0.010, Lon: 0.005},
		{Lat: 0.020, Lon: -0.005},
		{Lat: 0.030, Lon: 0.010},
	}

	summary, err := describer.Describe(t.Context(), encodeForTest(points))
	if err != nil {
		t.Fatalf("Describe: %v", err)
	}

	// The fake resolves every sample to Musterdorf.
	if len(summary.Along) != 1 {
		t.Errorf("Along = %+v, want one entry — every sample resolved to the same name", summary.Along)
	}

	if names := summary.Names(); len(names) != 1 || names[0] != "Musterdorf" {
		t.Errorf("Names() = %v, want [Musterdorf]", names)
	}
}

// A country-only answer contributes Country but is not a place "along" the
// route, and Empty() must not claim geography that Names() cannot produce.
func TestCountryOnlyAnswersAreNotListedAsPlaces(t *testing.T) {
	t.Parallel()

	reverser := &fakeReverser{places: map[string]store.Place{}}
	describer, _ := newDescriber(t, reverser)

	// Every key resolves to a country and nothing else.
	reverser.places = map[string]store.Place{}

	points := []Point{{Lat: 0, Lon: 0}, {Lat: 0.01, Lon: 0.01}}
	for _, p := range SamplePoints(points, 0) {
		reverser.places[CacheKey(testScope, p)] = store.Place{Country: "Testland"}
	}

	summary, err := describer.Describe(t.Context(), encodeForTest(points))
	if err != nil {
		t.Fatalf("Describe: %v", err)
	}

	if len(summary.Along) != 0 {
		t.Errorf("Along = %+v, want empty — no sample had a name", summary.Along)
	}
	if summary.Country != "Testland" {
		t.Errorf("Country = %q, want Testland", summary.Country)
	}
	if len(summary.Names()) != 0 {
		t.Errorf("Names() = %v, want none", summary.Names())
	}
	// Non-empty is correct here: the country did resolve. The doc comment says
	// so, and callers that need names must check Names().
	if summary.Empty() {
		t.Error("Empty() = true, but a country resolved")
	}
}

func TestEmptySummary(t *testing.T) {
	t.Parallel()

	if !(Summary{}).Empty() {
		t.Error("a zero Summary must be empty")
	}
	if (Summary{Country: "Testland"}).Empty() {
		t.Error("a summary with a country is not empty")
	}
}

// A cached place name that is not on the allow-list never reaches a title.
//
// The cache is written from filtered output today, so this is defense in
// depth rather than a live leak — but the allow-list is the privacy contract,
// and a contract enforced only where the value goes in is enforced by
// convention at the point it comes out. Tighten the list and every entry
// already cached would otherwise keep the old answer until it aged out.
func TestACachedPlaceIsRecheckedAgainstTheAllowList(t *testing.T) {
	t.Parallel()

	cache := store.NewMemory()

	// Seeded directly, as an entry written under older rules would be.
	for key, place := range map[string]store.Place{
		"poi":     {Name: "Dr Müller's Praxis", Kind: "doctors", Region: "Musterregion", Country: "Musterland"},
		"noKind":  {Name: "Somewhere", Region: "Musterregion", Country: "Musterland"},
		"village": {Name: "Musterdorf", Kind: "village", Region: "Musterregion", Country: "Musterland"},
		"river":   {Name: "Musterbach", Kind: "river", Region: "Musterregion", Country: "Musterland"},
	} {
		if err := cache.SavePlace(t.Context(), key, place); err != nil {
			t.Fatalf("SavePlace(%q): %v", key, err)
		}
	}

	describer, err := NewDescriber(DescriberConfig{
		Reverser: refusingReverser{t: t}, Cache: cache, Logger: quietLogger(),
	})
	if err != nil {
		t.Fatalf("NewDescriber: %v", err)
	}

	for _, tc := range []struct {
		key      string
		wantName string
	}{
		{key: "poi", wantName: ""},
		{key: "noKind", wantName: ""},
		{key: "village", wantName: "Musterdorf"},
		{key: "river", wantName: "Musterbach"},
	} {
		got, err := describer.resolve(t.Context(), tc.key, Point{})
		if err != nil {
			t.Fatalf("resolve(%q): %v", tc.key, err)
		}

		if got.Name != tc.wantName {
			t.Errorf("resolve(%q).Name = %q, want %q", tc.key, got.Name, tc.wantName)
		}

		// The coarse fields survive either way: they are what a title falls
		// back to when there is no usable place name.
		if got.Region != "Musterregion" || got.Country != "Musterland" {
			t.Errorf("resolve(%q) lost its region or country: %+v", tc.key, got)
		}
	}
}

// refusingReverser fails if it is called, so the test can only be exercising
// the cache path.
type refusingReverser struct {
	stubScope

	t *testing.T
}

func (r refusingReverser) Reverse(_ context.Context, _ Point) (store.Place, error) {
	r.t.Error("the geocoder was called for a cached key")

	return store.Place{}, errors.New("must not be called")
}

// Every kind the allow-list can produce is accepted by the read-side check,
// so the two cannot drift into disagreeing about what is allowed.
func TestEveryAllowedKindPassesTheReadSideCheck(t *testing.T) {
	t.Parallel()

	for _, field := range addressFields {
		if !IsAllowedKind(field.kind) {
			t.Errorf("kind %q is produced by the allow-list but rejected on read", field.kind)
		}
	}

	for category, types := range naturalFeatures {
		for _, kind := range types {
			if !IsAllowedKind(kind) {
				t.Errorf("kind %q (%s) is produced by the allow-list but rejected on read",
					kind, category)
			}
		}
	}

	for _, kind := range []string{"", "doctors", "shop", "amenity", "building", "office"} {
		if IsAllowedKind(kind) {
			t.Errorf("kind %q is accepted on read but is not on the allow-list", kind)
		}
	}
}

// A Reverser that answers with a point of interest is filtered on the way in.
//
// Reverser is an interface this package publishes and does not implement
// alone, so the allow-list cannot live only inside the Nominatim client.
// Filtering on the way out of the cache is not enough either: the first
// request for a coordinate is a cache miss, so an unfiltered name would reach
// the prompt once and then be stored next to the athlete's coordinates —
// exactly what the privacy rule exists to prevent.
func TestAGeocoderCannotIntroduceAPointOfInterest(t *testing.T) {
	t.Parallel()

	poi := store.Place{
		Name:    "Dr Müller's Praxis",
		Kind:    "doctors",
		Region:  "Musterregion",
		Country: "Musterland",
	}

	cache := store.NewMemory()

	describer, err := NewDescriber(DescriberConfig{
		Reverser: fixedReverser{place: poi}, Cache: cache, Logger: quietLogger(),
	})
	if err != nil {
		t.Fatalf("NewDescriber: %v", err)
	}

	// The first request, which is a cache miss.
	got, err := describer.resolve(t.Context(), "k", Point{})
	if err != nil {
		t.Fatalf("resolve: %v", err)
	}

	if got.Name != "" {
		t.Errorf("a point of interest reached the caller on a cache miss: %q", got.Name)
	}

	if got.Region != "Musterregion" || got.Country != "Musterland" {
		t.Errorf("the coarse fields were lost: %+v", got)
	}

	// And it was never written to the cache, so it is not sitting in Firestore
	// next to the coordinate it describes.
	cached, ok, err := cache.Place(t.Context(), "k")
	if err != nil || !ok {
		t.Fatalf("the answer was not cached (ok=%v, err=%v)", ok, err)
	}

	if cached.Name != "" {
		t.Errorf("a point of interest was persisted: %q", cached.Name)
	}
}

// An allowed name from a custom Reverser still comes through.
func TestAGeocodersAllowedNameSurvives(t *testing.T) {
	t.Parallel()

	village := store.Place{Name: "Musterdorf", Kind: "village", Region: "Musterregion"}

	describer, err := NewDescriber(DescriberConfig{
		Reverser: fixedReverser{place: village}, Cache: store.NewMemory(), Logger: quietLogger(),
	})
	if err != nil {
		t.Fatalf("NewDescriber: %v", err)
	}

	got, err := describer.resolve(t.Context(), "k", Point{})
	if err != nil {
		t.Fatalf("resolve: %v", err)
	}

	if got.Name != "Musterdorf" || got.Kind != "village" {
		t.Errorf("an allowed place was altered: %+v", got)
	}
}

// fixedReverser answers with the same place every time.
type fixedReverser struct {
	stubScope

	place store.Place
}

func (f fixedReverser) Reverse(_ context.Context, _ Point) (store.Place, error) {
	return f.place, nil
}

// Strava deletes tokens from a title that look like a hostname, so a place
// name must not arrive at the prompt looking like one.
//
// Observed live on 2026-08-24: "Über Ruhstorf a.d.Rott nach Pocking" was
// stored by Strava as "Über Ruhstorf  nach Pocking" — the token excised and
// both spaces left behind. Nominatim returns the compact official form, and
// this region is full of it.
func TestNormalizePlaceName(t *testing.T) {
	t.Parallel()

	for _, tc := range []struct {
		name string
		in   string
		want string
	}{
		{name: "the observed case", in: "Ruhstorf a.d.Rott", want: "Ruhstorf a. d. Rott"},
		{name: "another river", in: "Neustadt a.d.Donau", want: "Neustadt a. d. Donau"},
		{name: "ob der", in: "Rothenburg o.d.Tauber", want: "Rothenburg o. d. Tauber"},
		{name: "a single abbreviation", in: "St.Wolfgang", want: "St. Wolfgang"},

		// Already spaced, or nothing to do.
		{name: "already correct", in: "Ruhstorf a. d. Rott", want: "Ruhstorf a. d. Rott"},
		{name: "an ordinary name", in: "Pocking", want: "Pocking"},
		{name: "a hyphenated name", in: "Bad Griesbach-Therme", want: "Bad Griesbach-Therme"},
		{name: "empty", in: "", want: ""},

		// A trailing period ends a sentence rather than joining two letters.
		{name: "trailing period", in: "Sankt Wolfgang i.", want: "Sankt Wolfgang i."},

		// Digits are left alone: a decimal is not an abbreviation.
		{name: "a decimal", in: "Kilometer 12.5", want: "Kilometer 12.5"},
		// Left alone: the rule needs a letter on both sides, so a run
		// containing digits is untouched even though it has the shape. A
		// decimal in a name is likelier than a numeric hostname, and the
		// consequence of splitting one is worse.
		{name: "digits in the run", in: "B.12.3", want: "B.12.3"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()

			if got := NormalizePlaceName(tc.in); got != tc.want {
				t.Errorf("NormalizePlaceName(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

// The normalized form is what a title would carry, so it must not look like a
// host to the filter that mangled the original.
func TestNormalizedNamesCarryNoHostnameShape(t *testing.T) {
	t.Parallel()

	hostLike := regexp.MustCompile(`\p{L}+\.\p{L}+\.\p{L}+`)

	for _, raw := range []string{
		"Ruhstorf a.d.Rott", "Neustadt a.d.Donau", "Rothenburg o.d.Tauber",
	} {
		if !hostLike.MatchString(raw) {
			t.Errorf("%q does not have the shape this is about; the test proves nothing", raw)
		}

		if got := NormalizePlaceName(raw); hostLike.MatchString(got) {
			t.Errorf("NormalizePlaceName(%q) = %q, still hostname-shaped", raw, got)
		}
	}
}

// Describe normalizes the names it hands back, not just the helper.
//
// The unit test above proves the rewrite; this proves the pipeline applies it.
// Without this, deleting the call from Describe leaves every test green while
// the prompt goes back to receiving names Strava will mangle.
func TestDescribeNormalizesResolvedNames(t *testing.T) {
	t.Parallel()

	// Every sample resolves to the same dotted name, so the assertion does not
	// depend on which point the sampler happens to pick first.
	describer, _ := newDescriber(t, dottedReverser{})

	summary, err := describer.Describe(t.Context(), "_p~iF~ps|U_ulLnnqC_mqNvxq`@")
	if err != nil {
		t.Fatalf("Describe: %v", err)
	}

	names := summary.Names()
	if len(names) == 0 {
		t.Fatal("Names() is empty")
	}

	if names[0] != "Ruhstorf a. d. Rott" {
		t.Errorf("resolved name = %q, want the spaced form", names[0])
	}

	// The region and the country travel to the prompt too, on their own
	// fields. All three are asserted, so removing any one of the three
	// normalization calls fails this.
	if summary.Region != "Nieder. Bayern" {
		t.Errorf("Region = %q, want the spaced form", summary.Region)
	}

	if summary.Country != "Test. Land" {
		t.Errorf("Country = %q, want the spaced form", summary.Country)
	}
}

// dottedReverser answers every point with a name in the compact official form
// Nominatim returns for these places.
type dottedReverser struct{ stubScope }

func (dottedReverser) Reverse(_ context.Context, _ Point) (store.Place, error) {
	return store.Place{
		Name: "Ruhstorf a.d.Rott", Kind: "village",
		Region: "Nieder.Bayern", Country: "Test.Land",
	}, nil
}
