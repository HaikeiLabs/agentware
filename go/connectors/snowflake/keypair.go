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
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync"
	"time"
)

// ErrInvalidKeyPair is returned for a key_pair document that is not a JSON
// object or lacks a required key. The message is fixed: it never carries a
// value from the document.
var ErrInvalidKeyPair = errors.New("snowflake: invalid key_pair document")

// tokenRefreshMargin is how long before expiry TokenSource mints a new JWT.
const tokenRefreshMargin = 5 * time.Minute

// KeyPair is the database connector's snowflake_key_pair credential: the
// one secret setup field key_pair (kei-connector-contracts), which kei-proxy
// releases as an opaque credential. The private key is kept unexported and
// never formatted.
type KeyPair struct {
	// Account is the account identifier as configured (org-account form or
	// a locator with region), User the service user.
	Account, User string
	// Role, Warehouse and Database are the statement context; empty means
	// the user's defaults.
	Role, Warehouse, Database string

	privateKeyPEM []byte
}

// ParseKeyPair reads a key_pair document: a JSON object with account, user,
// private_key (an unencrypted PKCS#8 or PKCS#1 PEM) and optional role,
// warehouse and database. It checks the account identifier and the key so
// a bad document fails before any call. Errors never carry a value.
func ParseKeyPair(doc []byte) (KeyPair, error) {
	var raw struct {
		Account    string `json:"account"`
		User       string `json:"user"`
		Role       string `json:"role"`
		Warehouse  string `json:"warehouse"`
		Database   string `json:"database"`
		PrivateKey string `json:"private_key"`
	}
	if err := json.Unmarshal(doc, &raw); err != nil {
		return KeyPair{}, ErrInvalidKeyPair
	}
	if strings.TrimSpace(raw.Account) == "" || strings.TrimSpace(raw.User) == "" || strings.TrimSpace(raw.PrivateKey) == "" {
		return KeyPair{}, ErrInvalidKeyPair
	}
	if _, err := NormalizeAccountIdentifier(raw.Account); err != nil {
		return KeyPair{}, err
	}
	for _, r := range strings.ToLower(strings.TrimSpace(raw.Account)) {
		if !isHostRune(r) {
			return KeyPair{}, ErrInvalidAccount
		}
	}
	if _, err := normalizeUser(raw.User); err != nil {
		return KeyPair{}, err
	}
	if _, err := parsePrivateKey([]byte(raw.PrivateKey)); err != nil {
		return KeyPair{}, err
	}
	return KeyPair{
		Account:       strings.TrimSpace(raw.Account),
		User:          strings.TrimSpace(raw.User),
		Role:          raw.Role,
		Warehouse:     raw.Warehouse,
		Database:      raw.Database,
		privateKeyPEM: []byte(raw.PrivateKey),
	}, nil
}

// isHostRune reports a rune allowed in the account part of the SQL API host.
func isHostRune(r rune) bool {
	return r >= 'a' && r <= 'z' || r >= '0' && r <= '9' || r == '-' || r == '_' || r == '.'
}

// AccountURL is the account's SQL API origin:
// https://<account identifier, lower-cased>.snowflakecomputing.com.
func (k KeyPair) AccountURL() string {
	return "https://" + strings.ToLower(k.Account) + ".snowflakecomputing.com"
}

// JWT mints a key-pair JWT for the key pair's user (see JWT).
func (k KeyPair) JWT(now time.Time, ttl time.Duration) (string, error) {
	return JWT(k.Account, k.User, k.privateKeyPEM, now, ttl)
}

// TokenSource returns a token function for connection.SnowflakeConfig.Token:
// it mints a JWT with the given ttl and reuses it until it is within five
// minutes of expiry. now is the clock (time.Now when nil). Safe for
// concurrent use.
func (k KeyPair) TokenSource(ttl time.Duration, now func() time.Time) func(context.Context) (string, error) {
	if now == nil {
		now = time.Now
	}
	if ttl <= 0 || ttl > MaxTTL {
		ttl = MaxTTL
	}
	var mu sync.Mutex
	var token string
	var expires time.Time
	return func(context.Context) (string, error) {
		mu.Lock()
		defer mu.Unlock()
		t := now()
		if token != "" && t.Before(expires.Add(-tokenRefreshMargin)) {
			return token, nil
		}
		minted, err := k.JWT(t, ttl)
		if err != nil {
			return "", err
		}
		token, expires = minted, t.Add(ttl)
		return token, nil
	}
}

// String, GoString and Format never print the private key.
func (k KeyPair) String() string {
	return fmt.Sprintf("snowflake.KeyPair{Account:%q User:%q}", k.Account, k.User)
}

// GoString implements fmt.GoStringer.
func (k KeyPair) GoString() string { return k.String() }

// Format implements fmt.Formatter for every verb.
func (k KeyPair) Format(f fmt.State, _ rune) { _, _ = io.WriteString(f, k.String()) }
