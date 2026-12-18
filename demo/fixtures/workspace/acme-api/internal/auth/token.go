package auth

// ValidateToken checks the bearer token signature and expiry.
func ValidateToken(raw string) (Claims, error) {
	return parseAndVerify(raw, signingKey())
}
