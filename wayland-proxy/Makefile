# ── wayland-proxy Makefile ───────────────────────────────────────────────────
#
# Requires: gcc, no external libraries (pure POSIX + Linux sockets)
#
# Targets:
#   make            build the proxy binary
#   make clean      remove build artifacts
#   make run APP=<name>   build + run  (e.g. make run APP=gtk4-demo)

CC      := gcc
CFLAGS  := -Wall -Wextra -Wpedantic -std=c11 -g -O0 \
           -D_GNU_SOURCE \
           -Isrc
LDFLAGS :=

SRCDIR  := src
SRCS    := $(SRCDIR)/main.c       \
           $(SRCDIR)/proxy.c      \
           $(SRCDIR)/object_map.c \
           $(SRCDIR)/message_log.c

OBJS    := $(SRCS:.c=.o)
TARGET  := wayland-proxy

# ── Build ─────────────────────────────────────────────────────────────────────

.PHONY: all clean run

all: $(TARGET)

$(TARGET): $(OBJS)
	$(CC) $(OBJS) -o $@ $(LDFLAGS)
	@echo "────────────────────────────────────────"
	@echo " Built: ./$(TARGET)"
	@echo " Run:   ./$(TARGET) gtk4-demo  |  jq ."
	@echo "────────────────────────────────────────"

$(SRCDIR)/%.o: $(SRCDIR)/%.c
	$(CC) $(CFLAGS) -c $< -o $@

# ── Convenience target ────────────────────────────────────────────────────────

APP ?= gtk4-demo

run: all
	./$(TARGET) $(APP) | jq --unbuffered '.'

# ── Clean ─────────────────────────────────────────────────────────────────────

clean:
	rm -f $(OBJS) $(TARGET)
