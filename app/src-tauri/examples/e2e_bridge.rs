#[cfg(debug_assertions)]
fn main() {
    std::process::exit(javdbmagnet_lib::e2e_bridge::run_cli());
}

#[cfg(not(debug_assertions))]
fn main() {
    eprintln!("e2e_bridge example requires debug_assertions");
    std::process::exit(1);
}
