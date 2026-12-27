#include "Dex2C.h"

#include <pthread.h>
#include <string.h>

#include <map>
#include <string>
#include <tuple>

#include "ScopedLocalRef.h"
#include "ScopedPthreadMutexLock.h"
#include "well_known_classes.h"
#include "DynamicRegister.h"

// Obfuscated literals use thread-local storage. Cache keys must outlive
// the resolving thread and own their data.
struct MemberTriple {
    std::string owner, member, signature;
    MemberTriple(const char *cls, const char *name, const char *sig)
        : owner(cls), member(name ? name : ""), signature(sig ? sig : "") {}

    bool operator<(const MemberTriple &other) const {
        return std::tie(owner, member, signature) <
               std::tie(other.owner, other.member, other.signature);
    }
};

static std::map<MemberTriple, jfieldID> resvoled_fields;
static std::map<MemberTriple, jmethodID> resvoled_methods;
static std::map<MemberTriple, jclass> resvoled_classes;
static pthread_mutex_t resovle_method_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t resovle_field_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t resovle_class_mutex = PTHREAD_MUTEX_INITIALIZER;

static const int max_global_reference = 1500;

static void cache_well_known_classes(JNIEnv *env) {
    d2c::WellKnownClasses::Init(env);

    resvoled_classes[MemberTriple("Int", NULL, NULL)] = d2c::WellKnownClasses::primitive_int;
    resvoled_classes[MemberTriple("Long", NULL, NULL)] = d2c::WellKnownClasses::primitive_long;
    resvoled_classes[MemberTriple("Short", NULL, NULL)] = d2c::WellKnownClasses::primitive_short;
    resvoled_classes[MemberTriple("Char", NULL, NULL)] = d2c::WellKnownClasses::primitive_char;
    resvoled_classes[MemberTriple("Byte", NULL, NULL)] = d2c::WellKnownClasses::primitive_byte;
    resvoled_classes[MemberTriple("Boolean", NULL,
                                  NULL)] = d2c::WellKnownClasses::primitive_boolean;
    resvoled_classes[MemberTriple("Float", NULL, NULL)] = d2c::WellKnownClasses::primitive_float;
    resvoled_classes[MemberTriple("Double", NULL, NULL)] = d2c::WellKnownClasses::primitive_double;
}

void d2c_throw_exception(JNIEnv *env, const char *class_name, const char *message) {
    LOGD("d2c_throw_exception %s %s", class_name, message);
    ScopedLocalRef<jclass> c(env, env->FindClass(class_name));
    if (c.get()) {
        env->ThrowNew(c.get(), message);
    }
}

int64_t d2c_double_to_long(double val) {
    int64_t result;
    if (val != val) {  // NaN
        result = 0;
    } else if (val >= static_cast<double>(INT64_MAX)) {
        result = INT64_MAX;
    } else if (val < static_cast<double>(INT64_MIN)) {
        result = INT64_MIN;
    } else {
        result = static_cast<int64_t>(val);
    }
    return result;
}

int64_t d2c_float_to_long(float val) {
    int64_t result;
    if (val != val) {  // NaN
        result = 0;
    } else if (val >= static_cast<float>(INT64_MAX)) {
        result = INT64_MAX;
    } else if (val < static_cast<float>(INT64_MIN)) {
        result = INT64_MIN;
    } else {
        result = static_cast<int64_t>(val);
    }
    return result;
}

int32_t d2c_double_to_int(double val) {
    int32_t result;
    if (val != val) {
        result = 0;
    } else if (val >= static_cast<float>(INT32_MAX)) {
        result = INT32_MAX;
    } else if (val < static_cast<float>(INT32_MIN)) {
        result = INT32_MIN;
    } else {
        result = static_cast<int32_t>(val);
    }
    return result;
}

int32_t d2c_float_to_int(float val) {
    int32_t result;
    if (val != val) {
        result = 0;
    } else if (val >= static_cast<float>(INT32_MAX)) {
        result = INT32_MAX;
    } else if (val < static_cast<float>(INT32_MIN)) {
        result = INT32_MIN;
    } else {
        result = static_cast<int32_t>(val);
    }
    return result;
}

bool d2c_is_instance_of(JNIEnv *env, jobject instance, const char *class_name) {
    if (instance == NULL) {
        return false;
    }

    ScopedLocalRef<jclass> c(env, env->FindClass(class_name));
    if (c.get()) {
        return env->IsInstanceOf(instance, c.get());
    } else {
        return false;
    }
}

bool d2c_check_cast(JNIEnv *env, jobject instance, jclass clz, const char *class_name) {
    if (env->IsInstanceOf(instance, clz)) {
        return false;
    } else {
        d2c_throw_exception(env, "java/lang/ClassCastException", class_name);
        return true;
    }
}

bool d2c_resolve_class(JNIEnv *env, jclass *cached_class, const char *class_name) {
    // Fast path: if already resolved, no lock needed (jclass is a pointer-sized value,
    // assignment is atomic on all supported ABI targets).
    if (*cached_class) {
        return false;
    }

    MemberTriple triple(class_name, NULL, NULL);

    {
        ScopedPthreadMutexLock lock(&resovle_class_mutex);
        // Re-check under lock in case another thread raced us.
        if (*cached_class) {
            return false;
        }
        auto iter = resvoled_classes.find(triple);
        if (iter != resvoled_classes.end()) {
            *cached_class = (jclass) iter->second;
            return false;
        }
    }

    jclass clz = env->FindClass(class_name);
    if (clz) {
        ScopedPthreadMutexLock lock(&resovle_class_mutex);
        // FindClass can re-enter Java. Recheck the shared map after it returns.
        auto existing = resvoled_classes.find(triple);
        if (existing != resvoled_classes.end()) {
            env->DeleteLocalRef(clz);
            *cached_class = existing->second;
        } else if (resvoled_classes.size() >= (size_t)max_global_reference) {
            // Generated class slots are local to one JNI invocation.
            *cached_class = clz;
        } else {
            jclass global = (jclass)env->NewGlobalRef(clz);
            env->DeleteLocalRef(clz);
            if (!global) return true;
            resvoled_classes.emplace(triple, global);
            *cached_class = global;
        }
        return false;
    } else {
        return true;
    }
}

bool d2c_resolve_method(JNIEnv *env, jclass *cached_class, jmethodID *cached_method, bool is_static,
                        const char *class_name, const char *method_name, const char *signature) {
    if (*cached_method) {
        return false;
    }

    if (d2c_resolve_class(env, cached_class, class_name)) {
        return true;
    }

    MemberTriple triple(class_name, method_name, signature);
    {
        ScopedPthreadMutexLock lock(&resovle_method_mutex);

        auto iter = resvoled_methods.find(triple);
        if (iter != resvoled_methods.end()) {
            *cached_method = iter->second;
            return false;
        }
    }

    if (is_static) {
        *cached_method = env->GetStaticMethodID(*cached_class, method_name, signature);
    } else {
        *cached_method = env->GetMethodID(*cached_class, method_name, signature);
    }

    if (*cached_method && env->GetObjectRefType(*cached_class) == JNIGlobalRefType) {
        ScopedPthreadMutexLock lock(&resovle_method_mutex);
        resvoled_methods[triple] = *cached_method;
    }

    return *cached_method == NULL;
}

bool d2c_resolve_field(JNIEnv *env, jclass *cached_class, jfieldID *cached_field, bool is_static,
                       const char *class_name, const char *field_name, const char *signature) {
    if (*cached_field) {
        return false;
    }

    if (d2c_resolve_class(env, cached_class, class_name)) {
        return true;
    }

    MemberTriple triple(class_name, field_name, signature);
    {
        ScopedPthreadMutexLock lock(&resovle_field_mutex);

        auto iter = resvoled_fields.find(triple);
        if (iter != resvoled_fields.end()) {
            *cached_field = iter->second;
            return false;
        }
    }

    if (is_static) {
        *cached_field = env->GetStaticFieldID(*cached_class, field_name, signature);
    } else {
        *cached_field = env->GetFieldID(*cached_class, field_name, signature);
    }

    if (*cached_field && env->GetObjectRefType(*cached_class) == JNIGlobalRefType) {
        ScopedPthreadMutexLock lock(&resovle_field_mutex);
        resvoled_fields[triple] = *cached_field;
    }

    return *cached_field == NULL;
}

JNIEXPORT jint JNI_OnLoad(JavaVM *vm, void *reserved) {
    JNIEnv *env;

    if (vm->GetEnv((void **) &env, JNI_VERSION_1_6) != JNI_OK) {
        return JNI_ERR;
    }
    cache_well_known_classes(env);
    if (env->ExceptionCheck()) return JNI_ERR;
    const char *result = dynamic_register_compile_methods(env);
    if (result != nullptr || env->ExceptionCheck())
    {
        LOGD("Registration failed: %s", result ? result : "pending exception");
        return JNI_ERR;
    }
    return JNI_VERSION_1_6;
}
