plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val rawAppUrl = (project.findProperty("APP_URL")?.toString() ?: "").trim()
val escapedAppUrl = rawAppUrl.replace("\\", "\\\\").replace("\"", "\\\"")

val ksPath = System.getenv("KEYSTORE_PATH")?.takeIf { it.isNotBlank() }
val ksPassword = System.getenv("KEYSTORE_PASSWORD")?.takeIf { it.isNotBlank() }
val ksAlias = System.getenv("KEY_ALIAS")?.takeIf { it.isNotBlank() }
val ksKeyPassword = System.getenv("KEY_PASSWORD")?.takeIf { it.isNotBlank() }
val hasReleaseSigning = ksPath != null && ksPassword != null && ksAlias != null && ksKeyPassword != null && file(ksPath).exists()

android {
    namespace = "com.marketpulse.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.marketpulse.app"
        minSdk = 24
        targetSdk = 35
        versionCode = 3
        versionName = "1.0.2"

        buildConfigField("String", "DEFAULT_SERVER_URL", "\"$escapedAppUrl\"")
    }

    buildFeatures {
        buildConfig = true
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(ksPath!!)
                storePassword = ksPassword
                keyAlias = ksAlias
                keyPassword = ksKeyPassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = if (hasReleaseSigning) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.swiperefreshlayout:swiperefreshlayout:1.1.0")
}
