// Copyright 2026 Haikei Labs
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package snowflake

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// keyPairDoc is a synthetic key_pair document around the test-only key.
func keyPairDoc(t *testing.T, override map[string]string) []byte {
	t.Helper()
	pemBytes, err := os.ReadFile(filepath.Join(fixtureDir, "test-rsa-2048.p8.pem"))
	if err != nil {
		t.Fatal(err)
	}
	doc := map[string]string{
		"account":     "myorg-myaccount",
		"user":        "svc_reader",
		"role":        "KEI_READER",
		"warehouse":   "KEI_WH",
		"database":    "KEI_DB",
		"private_key": string(pemBytes),
	}
	for k, v := range override {
		if v == "" {
			delete(doc, k)
		} else {
			doc[k] = v
		}
	}
	b, _ := json.Marshal(doc)
	return b
}

func TestParseKeyPair(t *testing.T) {
	kp, err := ParseKeyPair(keyPairDoc(t, nil))
	if err != nil {
		t.Fatalf("ParseKeyPair: %v", err)
	}
	if kp.Account != "myorg-myaccount" || kp.User != "svc_reader" || kp.Role != "KEI_READER" ||
		kp.Warehouse != "KEI_WH" || kp.Database != "KEI_DB" {
		t.Errorf("parsed = %+v", kp)
	}
	if got := kp.AccountURL(); got != "https://myorg-myaccount.snowflakecomputing.com" {
		t.Errorf("AccountURL = %q", got)
	}
	locator, err := ParseKeyPair(keyPairDoc(t, map[string]string{"account": "XY12345.us-east-1"}))
	if err != nil {
		t.Fatal(err)
	}
	if got := locator.AccountURL(); got != "https://xy12345.us-east-1.snowflakecomputing.com" {
		t.Errorf("locator AccountURL = %q", got)
	}
}

func TestParseKeyPairRefusesWithoutEchoingValues(t *testing.T) {
	cases := map[string][]byte{
		"not json":         []byte("not-json-secret-value"),
		"no account":       keyPairDoc(t, map[string]string{"account": ""}),
		"no user":          keyPairDoc(t, map[string]string{"user": ""}),
		"no private key":   keyPairDoc(t, map[string]string{"private_key": ""}),
		"bad private key":  keyPairDoc(t, map[string]string{"private_key": "not-a-pem-secret-value"}),
		"host as account":  keyPairDoc(t, map[string]string{"account": "x.snowflakecomputing.com"}),
		"bad account rune": keyPairDoc(t, map[string]string{"account": "acct/../evil"}),
	}
	for name, doc := range cases {
		_, err := ParseKeyPair(doc)
		if err == nil {
			t.Errorf("%s: accepted", name)
			continue
		}
		if !errors.Is(err, ErrInvalidKeyPair) && !errors.Is(err, ErrInvalidKey) && !errors.Is(err, ErrInvalidAccount) {
			t.Errorf("%s: err = %v, want a package error", name, err)
		}
		if strings.Contains(err.Error(), "secret-value") || strings.Contains(err.Error(), "evil") {
			t.Errorf("%s: error echoes the document: %v", name, err)
		}
	}
}

func TestKeyPairNeverFormatsTheKey(t *testing.T) {
	kp, err := ParseKeyPair(keyPairDoc(t, nil))
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []string{fmt.Sprint(kp), fmt.Sprintf("%v", kp), fmt.Sprintf("%+v", kp), fmt.Sprintf("%#v", kp), fmt.Sprintf("%s", kp)} {
		if strings.Contains(s, "PRIVATE KEY") || strings.Contains(s, "MII") {
			t.Fatalf("formatted key pair carries the key: %s", s)
		}
	}
}

func TestTokenSourceCachesUntilNearExpiry(t *testing.T) {
	kp, err := ParseKeyPair(keyPairDoc(t, nil))
	if err != nil {
		t.Fatal(err)
	}
	now := time.Unix(1_700_000_000, 0)
	src := kp.TokenSource(30*time.Minute, func() time.Time { return now })
	first, err := src(context.Background())
	if err != nil {
		t.Fatalf("token: %v", err)
	}
	now = now.Add(20 * time.Minute)
	second, _ := src(context.Background())
	if second != first {
		t.Error("token re-minted while still fresh")
	}
	now = now.Add(6 * time.Minute) // 4 minutes left: refresh
	third, _ := src(context.Background())
	if third == first {
		t.Error("token not refreshed near expiry")
	}
	claims := decodeClaims(t, third)
	if claims.Sub != "MYORG-MYACCOUNT.SVC_READER" || claims.Iat != now.Unix() {
		t.Errorf("refreshed claims = %+v", claims)
	}
}

func decodeClaims(t *testing.T, token string) jwtClaims {
	t.Helper()
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		t.Fatalf("token has %d parts", len(parts))
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		t.Fatal(err)
	}
	var c jwtClaims
	if err := json.Unmarshal(raw, &c); err != nil {
		t.Fatal(err)
	}
	return c
}
