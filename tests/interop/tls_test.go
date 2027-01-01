package main

import (
	pb "example.org/interop/maxloreserver/v1"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"sync"
	"testing"
)

func TestDuplicates(t *testing.T) {
	p := platform{stored: make(map[string]*pb.InvokeRequest), attempts: make(map[string]int)}
	id := "event"
	var wg sync.WaitGroup
	for range 10 {
		wg.Go(func() {
			if _, err := p.save(&pb.InvokeRequest{EventId: &id}); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	if len(p.stored) != 1 || p.attempts[id] != 10 {
		t.Fatal("duplicate")
	}
	if _, err := p.save(&pb.InvokeRequest{EventId: &id, Actor: &id}); status.Code(err) != codes.AlreadyExists {
		t.Fatal("conflict")
	}
}
