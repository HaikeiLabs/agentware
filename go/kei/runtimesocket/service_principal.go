package runtimesocket

import (
	"fmt"
	"os"
	"strings"
)

// ServicePrincipalIdentity is a Kei service principal a runtime session is
// for, by name or by id. Exactly one of Name and ID is non-empty; anything
// else is ErrInvalidServicePrincipal. The session opened for it sends only
// service_principal_name or service_principal_id: no user, source or external
// id. The daemon refuses (invalid_session) a principal that is missing,
// disabled, expired or not bound to this runtime's agent.
type ServicePrincipalIdentity struct {
	// Name is the service principal's name.
	Name string
	// ID is the service principal's id.
	ID string
}

// String names the selector; it is never a credential.
func (i ServicePrincipalIdentity) String() string {
	if i.Name != "" {
		return fmt.Sprintf("name=%q", i.Name)
	}
	return fmt.Sprintf("id=%q", i.ID)
}

func (i ServicePrincipalIdentity) sessionKey() [3]string {
	if i.Name != "" {
		return [3]string{"service_principal", "name", i.Name}
	}
	return [3]string{"service_principal", "id", i.ID}
}

func (i ServicePrincipalIdentity) validate() error {
	nameSet := strings.TrimSpace(i.Name) != ""
	idSet := strings.TrimSpace(i.ID) != ""
	if nameSet == idSet {
		return ErrInvalidServicePrincipal
	}
	return nil
}

// sessionFields is the kei.session/v2 body fields a principal session sends:
// only its selector, beyond the schema.
func (i ServicePrincipalIdentity) sessionFields() map[string]any {
	if i.Name != "" {
		return map[string]any{"service_principal_name": i.Name}
	}
	return map[string]any{"service_principal_id": i.ID}
}

// fillSubject puts the principal into the session opened for it.
func (i ServicePrincipalIdentity) fillSubject(s *Session) {
	s.Principal = &i
}

// SessionIdentity is who a runtime session is for: a user, named by Identity
// (Source and ExternalID), or a Kei service principal, named by
// ServicePrincipalIdentity (Name or ID), for a headless bot that acts as
// itself rather than for a user.
type SessionIdentity interface {
	sessionKey() [3]string
	validate() error
	// sessionFields is the kei.session/v2 body fields the identity sends,
	// beyond the schema.
	sessionFields() map[string]any
	// fillSubject puts the identity's subject into the session opened for it.
	fillSubject(s *Session)
}

var (
	_ SessionIdentity = Identity{}
	_ SessionIdentity = (*Identity)(nil)
	_ SessionIdentity = ServicePrincipalIdentity{}
	_ SessionIdentity = (*ServicePrincipalIdentity)(nil)
)

// nilIdentity reports whether identity is nil: an untyped nil, or a nil
// *Identity or *ServicePrincipalIdentity.
func nilIdentity(identity SessionIdentity) bool {
	switch v := identity.(type) {
	case nil:
		return true
	case *Identity:
		return v == nil
	case *ServicePrincipalIdentity:
		return v == nil
	}
	return false
}

// servicePrincipalFromEnv is the principal named by KEI_SERVICE_PRINCIPAL_NAME
// or KEI_SERVICE_PRINCIPAL_ID in env, if either is set. env nil means the
// process environment. Both set is ErrInvalidServicePrincipal.
func servicePrincipalFromEnv(env map[string]string) (*ServicePrincipalIdentity, error) {
	lookup := func(k string) string {
		if env != nil {
			return env[k]
		}
		return os.Getenv(k)
	}
	name := strings.TrimSpace(lookup(ServicePrincipalNameEnv))
	id := strings.TrimSpace(lookup(ServicePrincipalIDEnv))
	if name == "" && id == "" {
		return nil, nil
	}
	if name != "" && id != "" {
		return nil, fmt.Errorf("set %s or %s, not both: %w", ServicePrincipalNameEnv, ServicePrincipalIDEnv, ErrInvalidServicePrincipal)
	}
	if name != "" {
		return &ServicePrincipalIdentity{Name: name}, nil
	}
	return &ServicePrincipalIdentity{ID: id}, nil
}
