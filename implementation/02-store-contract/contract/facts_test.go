package contract

import (
	"context"
	"reflect"
	"strings"
	"testing"
)

func TestConsoleFactsAreReadOnlyFulfillmentFacts(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("console-facts"), ProductID("product-plus"), 2)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: EventID("console-issued"), OrderID: order.ID, FinalizedAt: f.now.Add(1),
	}); err != nil {
		t.Fatal(err)
	}
	before := f.cdks.snapshotStats()
	facts, err := f.facts.FactsForOrder(context.Background(), order.ID)
	if err != nil {
		t.Fatal(err)
	}
	after := f.cdks.snapshotStats()
	if !reflect.DeepEqual(before, after) {
		t.Fatalf("fact read changed resources: before=%#v after=%#v", before, after)
	}
	if len(facts) != 2 || facts[0].Kind != FulfillmentReserved || facts[1].Kind != FulfillmentIssued {
		t.Fatalf("facts=%#v", facts)
	}
	if facts[0].RegistrationNote != "" || facts[1].RegistrationNote != StoreFulfillmentNote {
		t.Fatalf("registration notes=%q/%q", facts[0].RegistrationNote, facts[1].RegistrationNote)
	}
	for _, fact := range facts {
		if fact.Quantity != 2 || fact.Category != CategoryPlus || fact.SourceID != SourcePlus || len(fact.CDKRefs) != 2 {
			t.Fatalf("fact=%#v", fact)
		}
		if !strings.Contains(fact.String(), redactedCDK) {
			t.Fatalf("fact formatting is not redacted: %s", fact.String())
		}
	}
}

func TestConsoleFactsPreserveReleaseAndLateReacquireGenerations(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("console-late"), ProductID("product-pro-5x"), 2)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
		EventID: EventID("console-released"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: EventID("console-late-issued"), OrderID: order.ID, FinalizedAt: order.ExpiresAt.Add(1),
	}); err != nil {
		t.Fatal(err)
	}
	facts, err := f.facts.FactsForOrder(context.Background(), order.ID)
	if err != nil {
		t.Fatal(err)
	}
	wantKinds := []FulfillmentFactKind{
		FulfillmentReserved, FulfillmentReleased, FulfillmentReserved, FulfillmentIssued,
	}
	if len(facts) != len(wantKinds) {
		t.Fatalf("facts=%#v", facts)
	}
	for index, want := range wantKinds {
		if facts[index].Kind != want {
			t.Fatalf("fact %d kind=%q want=%q", index, facts[index].Kind, want)
		}
	}
	if facts[0].Generation != 1 || facts[1].Generation != 1 || facts[2].Generation != 2 || facts[3].Generation != 2 {
		t.Fatalf("generations=%d/%d/%d/%d", facts[0].Generation, facts[1].Generation, facts[2].Generation, facts[3].Generation)
	}
	if sameCDKRefs(facts[0].CDKRefs, facts[2].CDKRefs) {
		t.Fatal("late reacquire reused the released batch")
	}
	facts[0].CDKRefs[0] = CDKRef("mutated")
	again, err := f.facts.FactsForOrder(context.Background(), order.ID)
	if err != nil || again[0].CDKRefs[0] == CDKRef("mutated") {
		t.Fatalf("fact caller mutated persisted refs: facts=%#v err=%v", again, err)
	}
}

func TestConsoleFactSchemaContainsNoPaymentOrPlaintextFields(t *testing.T) {
	typeOfFact := reflect.TypeOf(FulfillmentFact{})
	for index := 0; index < typeOfFact.NumField(); index++ {
		name := strings.ToLower(typeOfFact.Field(index).Name)
		for _, forbidden := range []string{"payment", "transaction", "secret", "plaintext", "token", "cookie"} {
			if strings.Contains(name, forbidden) {
				t.Fatalf("console fact field %q contains forbidden semantic %q", name, forbidden)
			}
		}
	}
}

func TestFulfillmentFactIDEncodingCannotCollideOnSeparators(t *testing.T) {
	first := makeFulfillmentFactID(FulfillmentReserved, "order:1", "2", "batch")
	second := makeFulfillmentFactID(FulfillmentReserved, "order", "1:2", "batch")
	if first == second {
		t.Fatalf("length-prefixed fact IDs collided: %q", first)
	}
	if replay := makeFulfillmentFactID(FulfillmentReserved, "order:1", "2", "batch"); replay != first {
		t.Fatalf("fact ID is not deterministic: first=%q replay=%q", first, replay)
	}
}
