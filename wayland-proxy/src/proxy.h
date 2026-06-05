/*
 * proxy.h
 *
 * Core proxy event loop.
 *
 * run_proxy() takes two already-connected file descriptors:
 *   client_fd      : the GTK/Wayland app has connected to our socket
 *   compositor_fd  : our own connection to the real GNOME compositor
 *
 * It polls both ends, forwards every byte bidirectionally (preserving
 * SCM_RIGHTS ancillary file descriptors), and calls process_message()
 * on every complete Wayland message it observes.
 *
 * Returns 0 on clean disconnect, -1 on error.
 */

#pragma once

int run_proxy(int client_fd, int compositor_fd);
