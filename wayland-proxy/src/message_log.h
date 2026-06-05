/*
 * message_log.h
 *
 * Parses individual Wayland messages and emits structured JSON log lines.
 * Also updates the ObjectMap whenever a new object is created or destroyed.
 *
 * Wire format reminder:
 *   [uint32 object_id][uint16 msg_size | uint16 opcode][args...]
 *   - msg_size includes the 8-byte header
 *   - strings: uint32 len (incl. NUL) + bytes + padding to 4-byte boundary
 *   - all values are host byte order (little-endian on x86/ARM Linux)
 */

#pragma once

#include "object_map.h"
#include <stdint.h>
#include <stddef.h>

typedef enum {
    DIR_C2S,   /* Client → Compositor  (requests)  */
    DIR_S2C,   /* Compositor → Client  (events)    */
} MsgDirection;

/*
 * process_message() — called for every complete message we intercept.
 *
 * map      : live object registry (updated in-place for create/destroy)
 * dir      : which direction the message is travelling
 * obj_id   : the object this message is addressed to
 * opcode   : message opcode within that object's interface
 * args     : pointer to argument bytes  (after the 8-byte header)
 * args_len : byte count of args
 */
void process_message(ObjectMap   *map,
                     MsgDirection dir,
                     uint32_t     obj_id,
                     uint16_t     opcode,
                     const uint8_t *args,
                     size_t        args_len);
