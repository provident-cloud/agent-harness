Acme web planning sync -- transcript excerpt

alice: Okay, three things. The export endpoint, the flaky checkout test, and the on-call rota.

bob: On the export endpoint -- we decided last week CSV only, no Excel. I still think that's right.
alice: Agreed. Decision stands: CSV only for v1. Bob, can you have the API side merged by 2027-01-15?
bob: Yes. I'll have the API side merged by January 15.

carol: The checkout test failed again on main. Error is "TimeoutError: waiting for selector #pay-button exceeded 30000ms" in web/tests/checkout.spec.ts line 88.
alice: Carol, can you own that? Quarantine it today and find the root cause by end of next week.
carol: I'll quarantine it today. Root cause by 2027-01-09.

alice: On-call -- we still don't know if dave joins the rota in January. That's open until his manager answers.
bob: Also open: do we need rate limits on export? Nobody knows the expected volume yet.

alice: I'll send the rota draft to everyone by Friday.
