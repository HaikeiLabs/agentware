package runtimesocket

import (
	"fmt"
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

// selector is the wire field and trimmed value the session sends: the name
// when exactly one of Name and ID is non-empty after trimming, else
// ("", "").
func (i ServicePrincipalIdentity) selector() (field, value string) {
	name := strings.TrimSpace(i.Name)
	id := strings.TrimSpace(i.ID)
	switch {
	case name != "" && id == "":
		return "service_principal_name", name
	case name == "" && id != "":
		return "service_principal_id", id
	}
	return "", ""
}

// String names the selector; it is never a credential.
func (i ServicePrincipalIdentity) String() string {
	field, value := i.selector()
	if value == "" {
		return "service principal (invalid)"
	}
	return fmt.Sprintf("%s=%q", field, value)
}

func (i ServicePrincipalIdentity) sessionKey() [3]string {
	field, value := i.selector()
	return [3]string{"service_principal", strings.TrimPrefix(field, "service_principal_"), value}
}

func (i ServicePrincipalIdentity) validate() error {
	if _, value := i.selector(); value == "" {
		return ErrInvalidServicePrincipal
	}
	return nil
}

// sessionFields is the kei.session/v2 body fields a principal session sends:
// only its selector, beyond the schema.
func (i ServicePrincipalIdentity) sessionFields() map[string]any {
	field, value := i.selector()
	return map[string]any{field: value}
}

// normalized is the principal with only its selected field set, trimmed.
// An invalid principal (no selector) is returned unchanged.
func (i ServicePrincipalIdentity) normalized() ServicePrincipalIdentity {
	field, value := i.selector()
	switch field {
	case "service_principal_name":
		return ServicePrincipalIdentity{Name: value}
	case "service_principal_id":
		return ServicePrincipalIdentity{ID: value}
	}
	return i
}

// fillSubject puts the principal into the session opened for it.
func (i ServicePrincipalIdentity) fillSubject(s *Session) {
	p := i.normalized()
	s.ServicePrincipal = &p
}

// SessionIdentity is who a runtime session is for: a user, named by Identity
// (Source and ExternalID), or a Kei service principal, named by
// ServicePrincipalIdentity (Name or ID), for a headless bot that acts as
// itself rather than for a user. Identity and ServicePrincipalIdentity are
// the supported identities; their pointer forms behave like the values, a
// nil pointer is an invalid identity, and embedding these types is
// unsupported.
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
	name := strings.TrimSpace(lookupEnv(env, ServicePrincipalNameEnv))
	id := strings.TrimSpace(lookupEnv(env, ServicePrincipalIDEnv))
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
