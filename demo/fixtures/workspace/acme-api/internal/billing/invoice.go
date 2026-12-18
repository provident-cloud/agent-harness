package billing

// RenderInvoice builds the monthly PDF invoice for one customer account.
func RenderInvoice(account Account, month string) ([]byte, error) {
	return pdfTemplate.Execute(account, month)
}
