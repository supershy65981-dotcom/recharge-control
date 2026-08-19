package contract

import (
	"encoding/json"
	"fmt"
)

const redactedCDK = "[REDACTED-CDK]"

// SecretCDK preserves exact case while making common logging paths redact it.
type SecretCDK struct {
	value string
}

func NewSecretCDK(value string) (SecretCDK, error) {
	if value == "" {
		return SecretCDK{}, fmt.Errorf("%w: empty issued CDK", ErrInvalidInput)
	}
	return SecretCDK{value: value}, nil
}

func (s SecretCDK) reveal() string {
	return s.value
}

func (s SecretCDK) IsZero() bool {
	return s.value == ""
}

func (SecretCDK) String() string {
	return redactedCDK
}

func (SecretCDK) GoString() string {
	return redactedCDK
}

func (SecretCDK) MarshalText() ([]byte, error) {
	return []byte(redactedCDK), nil
}

func (SecretCDK) MarshalJSON() ([]byte, error) {
	return json.Marshal(redactedCDK)
}
