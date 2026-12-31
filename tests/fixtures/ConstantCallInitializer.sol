pragma solidity 0.4.25;

contract Detailed {
    function decimals() public view returns (uint8) {
        return 18;
    }
}

contract Token is Detailed {
    uint256 public constant INITIAL_SUPPLY = 3000 * (10 ** uint256(decimals()));
}
