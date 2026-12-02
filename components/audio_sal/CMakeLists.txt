
set(COMPONENT_ADD_INCLUDEDIRS "include")

set(COMPONENT_SRCS "audio_mem.c" "audio_mutex.c")

list(APPEND COMPONENT_REQUIRES efuse)

register_component()
